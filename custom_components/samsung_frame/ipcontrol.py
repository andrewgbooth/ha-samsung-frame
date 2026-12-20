"""Samsung IP Control client (JSON-RPC over HTTPS, port 1516).

Pure Python apart from the aiohttp transport factory, so the call logic can be
tested with a fake transport. Wire format as probed on a 2024 Frame
(QE43LS03DAUXXU):

* ``POST https://<tv>:1516/`` with a JSON-RPC 2.0 body, self-signed certificate.
* ``createAccessToken`` (no params) shows an Allow prompt on the TV and returns
  ``{"AccessToken": ...}``. The TV must be on and not in Art mode.
* Every other call carries ``params.AccessToken``.
* ``inputSourceControl`` and ``directVolumeControl`` answer ``-32601 Method not
  found`` while the TV is in Art mode; ``getTVStates`` fails with ``-32002``
  just after entering it. Both are transient states, not missing features.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

IP_PORT = 1516
CALL_TIMEOUT = 5.0
PAIR_TIMEOUT = 30.0

ERR_METHOD_NOT_FOUND = -32601
ERR_SERVER = -32002

Transport = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]


class IpControlError(Exception):
    """The TV answered with a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class IpStates:
    """The parts of getTVStates we use. volume is 0..1."""

    volume: Optional[float]
    muted: Optional[bool]
    input_source: Optional[str]  # "HDMI1".."HDMI3", as the TV reports it


def parse_states(result: dict[str, Any]) -> IpStates:
    level = result.get("volume")
    mute = result.get("mute")
    source = result.get("inputSource")
    return IpStates(
        volume=(
            min(max(level, 0), 100) / 100
            if isinstance(level, (int, float)) and not isinstance(level, bool)
            else None
        ),
        muted=(mute == "muteOn") if mute in ("muteOn", "muteOff") else None,
        input_source=str(source) if source else None,
    )


class IpControl:
    def __init__(self, transport: Transport, token: Optional[str] = None) -> None:
        self._transport = transport
        self._token = token
        self._id = 0

    async def _call(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        authed: bool = True,
        timeout: float = CALL_TIMEOUT,
    ) -> dict[str, Any]:
        self._id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        merged = dict(params or {})
        if authed:
            merged["AccessToken"] = self._token
        if merged:
            body["params"] = merged
        reply = await self._transport(body, timeout)
        if "error" in reply:
            err = reply["error"] or {}
            raise IpControlError(err.get("code", 0), str(err.get("message", "")))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    async def pair(self) -> str:
        """Ask the TV for an access token (the TV shows an Allow prompt)."""
        result = await self._call(
            "createAccessToken", authed=False, timeout=PAIR_TIMEOUT
        )
        token = result.get("AccessToken")
        if not token:
            raise IpControlError(0, "TV did not return an access token")
        self._token = str(token)
        return self._token

    async def states(self) -> IpStates:
        try:
            return parse_states(await self._call("getTVStates"))
        except IpControlError as err:
            if err.code != ERR_SERVER:
                raise
            await asyncio.sleep(1)  # just entered Art mode; try once more
            return parse_states(await self._call("getTVStates"))

    async def power(self) -> Optional[bool]:
        """True on (Art mode counts as on), False in standby, None if unclear.

        Answers in standby too, so it is the one reliable local power reading.
        """
        result = await self._call("powerControl")
        value = result.get("power")
        return (value == "powerOn") if value in ("powerOn", "powerOff") else None

    async def power_on(self) -> None:
        await self._call("powerControl", {"power": "powerOn"})

    async def power_off(self) -> None:
        await self._call("powerControl", {"power": "powerOff"})

    async def art_mode(self) -> Optional[bool]:
        result = await self._call("artModeControl")
        value = result.get("artMode")
        return (value == "artModeOn") if value in ("artModeOn", "artModeOff") else None

    async def set_art_mode(self, on: bool) -> None:
        await self._call(
            "artModeControl", {"artMode": "artModeOn" if on else "artModeOff"}
        )

    async def select_input(self, source: str) -> None:
        await self._call("inputSourceControl", {"inputSource": source})


def aiohttp_transport(session: Any, host: str) -> Transport:
    """A transport over an aiohttp session that skips TLS verification."""
    from aiohttp import ClientTimeout

    url = f"https://{host}:{IP_PORT}/"

    async def send(body: dict[str, Any], timeout: float) -> dict[str, Any]:
        async with session.post(
            url,
            json=body,
            headers={"Accept": "application/json"},
            timeout=ClientTimeout(total=timeout),
            ssl=False,
        ) as resp:
            data = await resp.json(content_type=None)
        return data if isinstance(data, dict) else {}

    return send
