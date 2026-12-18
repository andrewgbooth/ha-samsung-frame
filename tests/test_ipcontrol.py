"""IP Control client against a fake transport (wire format from a real Frame)."""

import asyncio

import pytest

from custom_components.samsung_frame.ipcontrol import (
    IpControl,
    IpControlError,
    parse_states,
)


class FakeTransport:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    async def __call__(self, body, timeout):
        self.sent.append((body, timeout))
        return self.replies.pop(0)


def ok(result):
    return {"jsonrpc": "2.0", "id": "1", "result": result}


def err(code, message="x"):
    return {"jsonrpc": "2.0", "id": "1", "error": {"code": code, "message": message}}


def run(coro):
    return asyncio.run(coro)


def test_pair_sends_no_token_and_stores_the_one_returned():
    async def go():
        t = FakeTransport([ok({"AccessToken": "tok"}), ok({"power": "powerOff"})])
        ip = IpControl(t)
        assert await ip.pair() == "tok"
        body, timeout = t.sent[0]
        assert body["method"] == "createAccessToken" and "params" not in body
        assert timeout > 10  # the user has to press Allow
        await ip.power_off()
        assert t.sent[1][0]["params"] == {"power": "powerOff", "AccessToken": "tok"}
    run(go())


def test_pair_without_token_in_reply_fails():
    async def go():
        with pytest.raises(IpControlError):
            await IpControl(FakeTransport([ok({})])).pair()
    run(go())


def test_calls_carry_the_token_and_params():
    async def go():
        t = FakeTransport([ok({"inputSource": "HDMI3"}), ok({"artMode": "artModeOff"})])
        ip = IpControl(t, "tok")
        await ip.select_input("HDMI3")
        await ip.set_art_mode(False)
        assert t.sent[0][0]["method"] == "inputSourceControl"
        assert t.sent[0][0]["params"] == {"inputSource": "HDMI3", "AccessToken": "tok"}
        assert t.sent[1][0]["params"] == {"artMode": "artModeOff", "AccessToken": "tok"}
    run(go())


def test_errors_are_raised_with_their_code():
    async def go():
        ip = IpControl(FakeTransport([err(-32601, "Method not found")]), "tok")
        with pytest.raises(IpControlError) as exc:
            await ip.select_input("HDMI1")
        assert exc.value.code == -32601
    run(go())


def test_art_mode_read():
    async def go():
        t = FakeTransport([ok({"artMode": "artModeOn"}), ok({"artMode": "artModeOff"}),
                           ok({})])
        ip = IpControl(t, "tok")
        assert await ip.art_mode() is True
        assert await ip.art_mode() is False
        assert await ip.art_mode() is None
    run(go())


def test_states_parsed_and_transient_server_error_retried(monkeypatch):
    async def go():
        async def no_sleep(_):
            pass

        monkeypatch.setattr(asyncio, "sleep", no_sleep)
        t = FakeTransport([
            err(-32002, "Server error"),
            ok({"volume": 10, "mute": "muteOff", "inputSource": "HDMI2"}),
        ])
        states = await IpControl(t, "tok").states()
        assert states.input_source == "HDMI2"
        assert states.volume == 0.10 and states.muted is False
        assert len(t.sent) == 2
    run(go())


def test_other_state_errors_are_not_retried():
    async def go():
        t = FakeTransport([err(-32601), ok({})])
        with pytest.raises(IpControlError):
            await IpControl(t, "tok").states()
        assert len(t.sent) == 1
    run(go())


def test_parse_states_tolerates_missing_and_odd_values():
    s = parse_states({"volume": 250, "mute": "weird"})
    assert s.volume == 1.0 and s.muted is None and s.input_source is None
    assert parse_states({"volume": True}).volume is None
    assert parse_states({"mute": "muteOn"}).muted is True
