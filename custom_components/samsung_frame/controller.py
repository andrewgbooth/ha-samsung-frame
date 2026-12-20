"""State machine for a Samsung Frame TV.

Pure Python (no Home Assistant imports) so it can be unit tested with a fake
backend. The backend hides *how* the TV is read and driven; the controller
decides *what* to do and verifies it actually worked.

Hard-won rules from testing on a real Frame:
* KEY_POWER is a toggle between Art mode and TV, never an off switch. Only
  press it when the Art mode state is known and a toggle is what we want.
* select_input is silently ignored in Art mode, so wake first.
* The cloud `source` echo is optimistic. Only trust it after the poll window.
* An unreachable TV is unknown, not off. Reporting "off" on a blip (or before
  the first read after a restart) lets "turn on when off" automations act on
  a TV that is actually on.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Protocol

_LOGGER = logging.getLogger(__name__)

KIND_HDMI = "hdmi"
KIND_TV = "tv"
KIND_ART = "art"

KEY_POWER = "KEY_POWER"
KEY_VOLUP = "KEY_VOLUP"
KEY_VOLDOWN = "KEY_VOLDOWN"
KEY_MUTE = "KEY_MUTE"


@dataclass(frozen=True)
class TvInput:
    """One selectable input. `key` is the backend source id (None for Art)."""

    name: str
    kind: str
    key: Optional[str]


@dataclass(frozen=True)
class Snapshot:
    """What the TV is doing right now.

    power is None when no reliable reading was available (TV unreachable).
    art is None when Art mode could not be determined.
    source is the raw backend source id (lower case) or None.
    volume (0..1) and muted come from IP Control (or the legacy cloud entity);
    None when unknown.
    """

    power: Optional[bool]
    art: Optional[bool]
    source: Optional[str]
    volume: Optional[float] = None
    muted: Optional[bool] = None


class Backend(Protocol):
    async def snapshot(self, refresh: bool = False) -> Snapshot: ...

    async def power_on(self) -> None: ...

    async def power_off(self) -> None: ...

    async def send_key(self, key: str) -> None: ...

    async def select_input(self, key: str) -> None: ...

    # Optional: async def set_art(self, on: bool) -> bool
    # Enter/leave Art mode directly; False means "not supported, use the key".


@dataclass(frozen=True)
class Timings:
    poll: float = 1.0
    power_timeout: float = 30.0
    # Static pause after a cold power-on before sending any key: the TV ignores
    # keys until it has finished waking (its wakeup event arrives ~6 s after
    # power-on) and reports a stale Art mode "on" while in standby.
    wake_delay: float = 10.0
    # After that pause, wait for a fresh Art mode reading (the backend forgets
    # the stale one at power-on): poll every status_poll up to status_timeout.
    status_poll: float = 5.0
    status_timeout: float = 60.0
    art_timeout: float = 15.0
    art_settle: float = 1.5
    wake_settle: float = 2.0
    input_settle: float = 2.0      # after sending an input command
    verify_delay: float = 16.0     # the cloud source echo is optimistic; wait it out
    attempts: int = 2
    operation_timeout: float = 120.0
    # How long an unreachable TV keeps its last known state (flagged as
    # unconfirmed) before it is reported off. Before the first reading the
    # state is unknown for up to this long.
    unknown_grace: float = 300.0


class FrameController:
    """Select inputs, power on/off, and report the verified source."""

    def __init__(
        self,
        backend: Backend,
        inputs: list[TvInput],
        timings: Timings = Timings(),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend = backend
        self._inputs = list(inputs)
        self._by_name = {i.name: i for i in inputs}
        self._t = timings
        self._sleep = sleep
        self._monotonic = monotonic
        self._task: Optional[asyncio.Task] = None
        self._snap = Snapshot(False, False, None)
        self._source: Optional[str] = None
        self._last: Optional[TvInput] = None
        self._last_hdmi: Optional[TvInput] = None
        self._optimistic: Optional[str] = None
        self._has_state = False  # a real reading (or grace expiry) happened
        self._unknown_since: Optional[float] = None
        self._stale = False  # showing the last known state, TV unreachable
        self._guessed = False  # on, but the current input could not be read
        self._listeners: list[Callable[[], None]] = []

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Be told when the reported state changes outside a poll."""
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def _notify(self) -> None:
        for callback in list(self._listeners):
            callback()

    # ----- read side -------------------------------------------------

    @property
    def source_list(self) -> list[str]:
        return [i.name for i in self._inputs]

    @property
    def is_on(self) -> Optional[bool]:
        """None until the TV has been read once (never guess "off")."""
        if self._optimistic is not None:
            return True
        if not self._has_state:
            return None
        return bool(self._snap.power)

    @property
    def source(self) -> Optional[str]:
        """The verified source, the requested one while switching, or the
        last known one (flagged unconfirmed) when it cannot be read."""
        return self._optimistic or self._source

    @property
    def volume_level(self) -> Optional[float]:
        return self._snap.volume if self._snap.power else None

    @property
    def is_volume_muted(self) -> Optional[bool]:
        return self._snap.muted if self._snap.power else None

    @property
    def source_unconfirmed(self) -> bool:
        return self._optimistic is not None or self._stale or self._guessed

    @property
    def transitioning(self) -> bool:
        return self._task is not None and not self._task.done()

    async def async_wait_idle(self) -> None:
        """Wait for any running command, including its background check."""
        if self._task is not None:
            await asyncio.wait({self._task})

    @property
    def last_input_name(self) -> Optional[str]:
        return self._last.name if self._last else None

    @property
    def last_hdmi_input_name(self) -> Optional[str]:
        """The last picture input (never Art mode), for waking to a picture."""
        return self._last_hdmi.name if self._last_hdmi else None

    def restore_last_input(
        self, name: Optional[str], hdmi_name: Optional[str] = None
    ) -> None:
        if name in self._by_name and self._last is None:
            self._last = self._by_name[name]
        if self._last_hdmi is None:
            for candidate in (hdmi_name, name):
                found = self._by_name.get(candidate) if candidate else None
                if found is not None and found.kind != KIND_ART:
                    self._last_hdmi = found
                    break

    async def async_refresh(self) -> None:
        """Poll the TV. Skipped mid-transition so we never report echoes."""
        if self.transitioning:
            return
        await self._apply(await self._backend.snapshot())

    async def _apply(self, snap: Snapshot) -> None:
        if snap.power is None:
            self._apply_unknown()
            return
        self._unknown_since = None
        self._stale = False
        self._has_state = True
        self._snap = snap
        current = self._input_for(snap)
        if current is not None:
            self._source = current.name
            self._guessed = False
            self._remember(current)
        elif snap.power:
            # On, but the input could not be read (a failed read, or Art mode
            # unknown): keep the last known input rather than dropping it,
            # and say it is unconfirmed.
            self._source = self._last.name if self._last else None
            self._guessed = True
        else:
            self._source = None
            self._guessed = False

    def _apply_unknown(self) -> None:
        now = self._monotonic()
        if self._unknown_since is None:
            self._unknown_since = now
        if now - self._unknown_since < self._t.unknown_grace:
            self._stale = self._has_state  # keep the last known state, flagged
            return
        if not self._has_state or self._snap.power:
            _LOGGER.debug("TV unreachable for %.0f s; reporting off", now - self._unknown_since)
        self._has_state = True
        self._stale = False
        self._guessed = False
        self._snap = Snapshot(False, False, None)
        self._source = None

    def _remember(self, current: TvInput) -> None:
        self._last = current
        if current.kind != KIND_ART:
            self._last_hdmi = current

    def _input_for(self, snap: Snapshot) -> Optional[TvInput]:
        if not snap.power:
            return None
        if snap.art:
            return next((i for i in self._inputs if i.kind == KIND_ART), None)
        return next(
            (i for i in self._inputs if i.key and i.key == snap.source), None
        )

    # ----- commands --------------------------------------------------

    async def _start(self, run) -> bool:
        """Run a command as a task; a newer command cancels an older one.

        Returns as soon as the command's foreground part is done. Slower
        verification carries on in the background and corrects the state
        if the TV did not do what it was told.
        """
        await self._cancel_running()
        fg: asyncio.Future = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(run(fg))
        self._task = task
        await asyncio.wait({fg, task}, return_when=asyncio.FIRST_COMPLETED)
        return bool(fg.done() and not fg.cancelled() and fg.result())

    async def _cancel_running(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})
            self._optimistic = None

    async def async_select_source(self, name: str) -> bool:
        target = self._by_name.get(name)
        if target is None:
            raise ValueError(f"Unknown source: {name}")
        return await self._start(lambda fg: self._run_select(target, fg))

    async def async_turn_on(self) -> bool:
        target = self._last or (self._inputs[0] if self._inputs else None)
        if target is None:
            return False
        return await self.async_select_source(target.name)

    async def async_turn_off(self) -> bool:
        return await self._start(self._run_off)

    async def _run_select(self, target: TvInput, fg: asyncio.Future) -> None:
        previous = self._last
        # Show the request straight away, flagged as unconfirmed; it is
        # replaced by the verified state when the checks finish.
        self._optimistic = target.name
        self._notify()
        ok = False
        try:
            try:
                ok = await asyncio.wait_for(
                    self._switch(target), self._t.operation_timeout
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - quiet failure by design
                _LOGGER.warning("Switching to %s failed", target.name, exc_info=True)
            if ok:
                self._last = target
            _resolve(fg, ok)
            if ok and target.kind != KIND_ART:
                ok = await self._verify(target)
                if ok:
                    self._last_hdmi = target
                else:
                    self._last = previous
        except asyncio.CancelledError:
            _resolve(fg, False)
            raise
        if not ok:
            _LOGGER.warning("Could not reach %s; reporting actual state", target.name)
        # Read the real state before dropping the optimistic one: anything that
        # writes the entity state in between would otherwise show the
        # pre-command snapshot (e.g. "off") for a moment.
        await self._resync()
        self._optimistic = None
        self._notify()

    async def _run_off(self, fg: asyncio.Future) -> None:
        ok = False
        try:
            try:
                await self._backend.power_off()
                snap = await asyncio.wait_for(
                    self._wait(lambda s: s.power is False, self._t.power_timeout),
                    self._t.operation_timeout,
                )
                ok = snap is not None
                if not ok:
                    _LOGGER.warning("TV did not power off")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Power off failed", exc_info=True)
            _resolve(fg, ok)
        except asyncio.CancelledError:
            _resolve(fg, False)
            raise
        await self._resync()
        self._notify()

    async def async_volume_up(self) -> bool:
        return await self._volume_key(KEY_VOLUP)

    async def async_volume_down(self) -> bool:
        return await self._volume_key(KEY_VOLDOWN)

    async def async_mute_volume(self, mute: bool) -> bool:
        """KEY_MUTE toggles, so only press it when the state would change."""
        if self.is_volume_muted is mute:
            return True
        return await self._volume_key(KEY_MUTE)

    async def _volume_key(self, key: str) -> bool:
        """Send a volume key locally, only while the TV is on an input.

        Local keys avoid the cloud's lag; doing nothing when off or in Art
        mode means a volume press can never wake the TV.
        """
        if self.transitioning:
            return False
        snap = await self._backend.snapshot()
        if not snap.power or snap.art:
            _LOGGER.debug("Ignoring %s: TV is off, unknown or in Art mode", key)
            return False
        try:
            await self._backend.send_key(key)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Sending %s failed", key, exc_info=True)
            return False
        return True

    # ----- internals -------------------------------------------------

    async def _resync(self) -> None:
        try:
            await self._apply(await self._backend.snapshot(refresh=True))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Resync failed", exc_info=True)

    async def _wait(
        self,
        predicate: Callable[[Snapshot], bool],
        timeout: float,
        poll: Optional[float] = None,
    ) -> Optional[Snapshot]:
        deadline = self._monotonic() + timeout
        while True:
            snap = await self._backend.snapshot(refresh=True)
            if predicate(snap):
                return snap
            if self._monotonic() >= deadline:
                return None
            await self._sleep(self._t.poll if poll is None else poll)

    async def _switch(self, target: TvInput) -> bool:
        snap = await self._backend.snapshot(refresh=True)
        if not snap.power:
            await self._backend.power_on()
            woke = await self._wait(lambda s: s.power, self._t.power_timeout)
            if woke is None:
                _LOGGER.warning("TV did not power on")
                return False
            await self._sleep(self._t.wake_delay)
            # Art mode may read "on" briefly while booting; only act on a
            # reading taken after the TV has settled. Best effort: if it never
            # arrives, _to_art refuses to press power blindly.
            await self._wait(
                lambda s: s.art is not None,
                self._t.status_timeout,
                self._t.status_poll,
            )
            snap = await self._backend.snapshot(refresh=True)
        if target.kind == KIND_ART:
            return await self._to_art(snap)
        return await self._to_input(target, snap)

    async def _set_art(self, on: bool) -> bool:
        """Set Art mode directly if the backend can. False: use the key."""
        setter = getattr(self._backend, "set_art", None)
        if setter is None:
            return False
        try:
            if not await setter(on):
                return False
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Direct Art mode %s failed; using the power key", on, exc_info=True)
            return False
        reached = await self._wait(lambda s: s.art is on, self._t.art_timeout)
        if reached is None:
            _LOGGER.debug("Art mode did not become %s after direct command", on)
            return False
        await self._sleep(self._t.art_settle if on else self._t.wake_settle)
        return True

    async def _to_art(self, snap: Snapshot) -> bool:
        if snap.art is True:
            return True
        if await self._set_art(True):
            return True
        snap = await self._backend.snapshot(refresh=True)
        if snap.art is None:
            _LOGGER.warning("Art mode state unknown; not pressing power blindly")
            return False
        for _ in range(self._t.attempts):
            if snap.art:
                return True
            await self._backend.send_key(KEY_POWER)
            reached = await self._wait(lambda s: bool(s.art), self._t.art_timeout)
            if reached is not None:
                await self._sleep(self._t.art_settle)
                return True
            snap = await self._backend.snapshot(refresh=True)
        return bool(snap.art)

    async def _wake_from_art(self) -> bool:
        if await self._set_art(False):
            return True
        if (await self._backend.snapshot(refresh=True)).art is False:
            return True
        for attempt in range(self._t.attempts):
            await self._backend.send_key(KEY_POWER)
            woke = await self._wait(lambda s: s.art is False, self._t.art_timeout)
            if woke is not None:
                await self._sleep(self._t.wake_settle)
                return True
            if attempt + 1 == self._t.attempts:
                break
            snap = await self._backend.snapshot(refresh=True)
            if snap.art is not True:
                break  # KEY_POWER toggles Art mode; never press it blindly
        _LOGGER.warning("TV stayed in Art mode after power key")
        return False

    async def _to_input(self, target: TvInput, snap: Snapshot) -> bool:
        """Foreground: wake if needed and send the input command, once."""
        if snap.art and not await self._wake_from_art():
            return False
        await self._backend.select_input(target.key)
        await self._sleep(self._t.input_settle)
        snap = await self._backend.snapshot(refresh=True)
        if snap.art:  # still (or back) in Art mode: the command was ignored
            if not await self._wake_from_art():
                return False
            await self._backend.select_input(target.key)
            await self._sleep(self._t.input_settle)
        return True

    async def _verify(self, target: TvInput) -> bool:
        """Background: confirm after the cloud poll window.

        Resends only if the TV clearly reverted to a different known input
        (e.g. HDMI-CEC pulled it back). Resending to a TV that is merely
        slow just pops the source banner, so unknown state is not retried.
        """
        for attempt in range(self._t.attempts):
            await self._sleep(self._t.verify_delay)
            snap = await self._backend.snapshot(refresh=True)
            if snap.power is None:
                return True  # unreachable: inconclusive, do not undo the switch
            if snap.art or not snap.power:
                return False
            if snap.source == target.key or snap.source is None:
                return True
            if attempt + 1 == self._t.attempts:
                break  # no resend after the last check: its echo would lie
            _LOGGER.debug("TV is on %s, wanted %s; resending", snap.source, target.key)
            await self._backend.select_input(target.key)
            await self._sleep(self._t.input_settle)
        return False


def _resolve(fg: asyncio.Future, value: bool) -> None:
    if not fg.done():
        fg.set_result(value)
