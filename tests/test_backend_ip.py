"""HABackend over IP Control, with Home Assistant stubbed out."""

import asyncio
import sys
import types

import pytest

if "homeassistant.core" not in sys.modules:
    ha = types.ModuleType("homeassistant")
    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    ha.core = core
    sys.modules.setdefault("homeassistant", ha)
    sys.modules["homeassistant.core"] = core

from custom_components.samsung_frame import backend as backend_mod  # noqa: E402
from custom_components.samsung_frame.backend import HABackend  # noqa: E402
from custom_components.samsung_frame.ipcontrol import IpControlError, IpStates  # noqa: E402


class FakeIp:
    def __init__(self, art=False, states=None, fail_off=False, stuck_art=False):
        self.art, self.states_value = art, states
        self.fail_off, self.stuck_art = fail_off, stuck_art
        self.calls = []

    async def states(self):
        return self.states_value

    async def art_mode(self):
        return self.art

    async def set_art_mode(self, on):
        self.calls.append(("art", on))
        if not self.stuck_art:
            self.art = on

    async def select_input(self, source):
        self.calls.append(("select", source))

    async def power_off(self):
        self.calls.append(("off",))
        if self.fail_off:
            raise IpControlError(0, "nope")

    async def power_on(self):
        self.calls.append(("on",))


class FakeStates:
    def get(self, _):
        return None


class FakeHass:
    states = FakeStates()


def make(ip=None, st=None):
    b = object.__new__(HABackend)
    b._hass = FakeHass()
    b._ip = ip
    b._st = st
    b._art = False
    b._art_kick = asyncio.Event()
    b._ip_states = None
    b._ip_states_at = 0.0
    st_calls = []

    async def st_call(service, data=None):
        st_calls.append((service, data))

    async def local_power():
        return True

    b._st_call = st_call
    b._local_power = local_power
    b.st_calls = st_calls
    return b


def run(coro):
    return asyncio.run(coro)


def test_snapshot_reads_source_and_volume_from_ip_control():
    async def go():
        ip = FakeIp(states=IpStates(0.3, True, "HDMI2"))
        snap = await make(ip).snapshot()
        assert (snap.power, snap.source, snap.volume, snap.muted) == (
            True, "hdmi2", 0.3, True,
        )
    run(go())


def test_snapshot_survives_ip_state_read_failure():
    async def go():
        ip = FakeIp()

        async def boom():
            raise IpControlError(-32002, "Server error")

        ip.states = boom
        snap = await make(ip).snapshot()
        assert snap.power and snap.source is None
    run(go())


def test_select_input_leaves_art_mode_first():
    async def go():
        ip = FakeIp(art=True)
        await make(ip).select_input("hdmi3")
        assert ip.calls == [("art", False), ("select", "HDMI3")]
    run(go())


def test_select_input_without_art_mode_just_selects():
    async def go():
        ip = FakeIp(art=False)
        await make(ip).select_input("hdmi1")
        assert ip.calls == [("select", "HDMI1")]
    run(go())


def test_select_input_gives_up_if_art_mode_will_not_clear(monkeypatch):
    async def go():
        monkeypatch.setattr(backend_mod, "ART_EXIT_TIMEOUT", 0.0)
        ip = FakeIp(art=True, stuck_art=True)
        with pytest.raises(IpControlError):
            await make(ip).select_input("hdmi2")
        assert ("select", "HDMI2") not in ip.calls
    run(go())


def test_power_off_uses_ip_control_not_smartthings():
    async def go():
        b = make(FakeIp(), st="media_player.tv")
        await b.power_off()
        assert b._ip.calls == [("off",)] and b.st_calls == []
    run(go())


def test_power_off_falls_back_to_smartthings_when_available():
    async def go():
        b = make(FakeIp(fail_off=True), st="media_player.tv")
        await b.power_off()
        assert b.st_calls == [("turn_off", None)]
    run(go())


def test_power_off_error_surfaces_without_smartthings():
    async def go():
        with pytest.raises(IpControlError):
            await make(FakeIp(fail_off=True)).power_off()
    run(go())


def test_non_hdmi_input_needs_smartthings():
    async def go():
        with pytest.raises(ConnectionError):
            await make(FakeIp()).select_input("digital_tv")
        b = make(FakeIp(), st="media_player.tv")
        await b.select_input("digital_tv")
        assert b.st_calls == [("select_source", {"source": "digital_tv"})]
    run(go())
