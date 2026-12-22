"""An inbound WhatsApp message the bridge accepted reaches the gateway or an ERROR line counts it.

WhatsApp does not send it again, so a stop, a full bridge queue, a failing handler and an unreadable
message each used to lose messages with nothing in the gateway's log. The adapter runs here against an
HTTP stand-in for the bridge that follows its poll protocol (``scripts/whatsapp-bridge/inbound_queue.js``,
tested with the real bridge in ``inbound_queue.test.mjs``).
"""

import asyncio
import logging
import stat
from types import SimpleNamespace

import pytest
from aiohttp import web

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.run_runtime import drain_gateway_runtime
from plugins.platforms.whatsapp import adapter as wa
from tests.waiting import async_wait_until

CHAT = "15550002222@s.whatsapp.net"
SECRET = "do not log this"


def _message(message_id, body=None, **extra):
    return {"messageId": message_id, "chatId": CHAT, "senderId": CHAT, "senderName": "Someone",
            "isGroup": False, "body": body or f"{SECRET} {message_id}", **extra}


class _Bridge:
    """GET /messages as bridge.js answers it: a response's messages stay until it is acknowledged."""

    def __init__(self):
        self.queue, self.served, self.ids, self.dropped, self.unread = [], [], 0, 0, 0
        self.fail_next, self.final_polls = 0, 0

    async def messages(self, request):
        if self.ids and request.query.get("ack", str(self.ids)) == str(self.ids):  # no ack: a poll takes what the last one served
            self.queue = self.queue[len(self.served):]
            self.dropped = self.unread = 0
        self.ids += 1
        self.served = list(self.queue)
        self.final_polls += request.query.get("final") == "1"
        if self.fail_next:
            self.fail_next -= 1
            request.transport.close()  # the queue was read, the response never arrives
        return web.json_response(
            [*self.served, {"event": "poll_receipt", "id": self.ids, "dropped": self.dropped, "unread": self.unread}])

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/messages", self.messages)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


@pytest.fixture
def fast(monkeypatch):
    """The poll interval and the retry pause, without waiting them out."""
    real = asyncio.sleep
    monkeypatch.setattr(wa.asyncio, "sleep", lambda delay, *args: real(min(delay, 0.01), *args))


def _start(bridge, tmp_path, *, owned=True, **extra):
    """An adapter as connect() leaves it: attached to the bridge and polling → ``(adapter, handled events)``."""
    adapter = wa.WhatsAppAdapter(PlatformConfig(enabled=True, extra={
        "session_path": str(tmp_path / "wa" / "session"), "dm_policy": "allowlist", "group_policy": "allowlist",
        "allow_from": [CHAT], "group_allow_from": ["group-1@g.us"], "bridge_port": bridge.port, **extra}))
    adapter._bridge_port, adapter._bridge_token = bridge.port, "t"
    handled = []

    async def handler(event):
        handled.append(event)

    adapter.set_message_handler(handler)
    adapter._mark_connected()
    # Owned: a bridge process this adapter stops. It has already exited here; the queue is what matters.
    process = SimpleNamespace(pid=2 ** 22 + 1, returncode=None, poll=lambda: process.returncode,
                              terminate=lambda: setattr(process, "returncode", 0), kill=lambda: None)
    adapter._terminate_bridge = lambda *, force: process.terminate()
    adapter._attach_to_bridge(process if owned else None)
    return adapter, handled


async def _stop_gateway(adapter):
    """The gateway's own stop order: the drain withdraws the handlers, then each adapter is torn down."""
    runner = GatewayRunner(GatewayConfig(platforms={}))
    runner.adapters = {Platform.WHATSAPP: adapter}
    runner.session_runtime_descriptor = {"state": "ready"}
    adapter.gateway_runner = runner
    await drain_gateway_runtime(runner)
    assert adapter._message_handler is None
    return lambda: runner._bounded_adapter_teardown(adapter, Platform.WHATSAPP)


def _errors(caplog):
    lines = [r.getMessage() + str(r.exc_text or "") for r in caplog.records if r.levelno >= logging.ERROR]
    for line in lines:
        assert SECRET not in line and "15550002222" not in line and "Someone" not in line, line
    return lines


async def _handled(handled, count):
    await async_wait_until(lambda: len(handled) >= count, what=f"{count} handled message(s)")
    return handled


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [["M1"], ["M1", "M2", "M3"]], ids=["single", "burst"])
async def test_a_stop_keeps_held_text_and_what_arrives_while_it_drains(tmp_path, caplog, ids):
    held = [_message(i) for i in ids]
    async with _Bridge() as bridge:
        bridge.queue = list(held)
        adapter, handled = _start(bridge, tmp_path, text_batch_delay_seconds=2)
        await async_wait_until(lambda: adapter._pending_text_batches, what="text held for merging")
        teardown = await _stop_gateway(adapter)
        # Every held message is on disk before the drain goes on: a later SIGKILL cannot take it.
        spool = tmp_path / "wa" / "session-inbound"
        assert len(list(spool.glob("*.json"))) == len(ids)
        assert {stat.S_IMODE(p.stat().st_mode) for p in spool.glob("*.json")} == {0o600}
        bridge.queue.append(_message("DURING"))
        await async_wait_until(lambda: len(list(spool.glob("*.json"))) == len(ids) + 1, what="drain arrival spooled")
        bridge.queue.append(_message("LAST"))
        await teardown()
        assert bridge.final_polls == 1
        assert handled == []

        bridge.queue = []
        adapter, handled = _start(bridge, tmp_path)
        (event,) = await _handled(handled, 1)
        want = [*held, _message("DURING"), _message("LAST")]
        assert event.text.split("\n") == [m["body"] for m in want]
        assert event.raw_message == want[0]
        if hasattr(event, "raw_messages"):
            assert event.raw_messages == want
        assert list(spool.iterdir()) == []
        await adapter.disconnect()

        adapter, handled = _start(bridge, tmp_path)
        bridge.queue = [_message("NEW", chatId="group-1@g.us", isGroup=True)]
        assert [e.message_id for e in await _handled(handled, 1)] == ["NEW"], "a handled message was dispatched again"
        await adapter.disconnect()
    assert _errors(caplog) == []


@pytest.mark.asyncio
async def test_a_stop_keeps_the_unread_rest_of_a_poll_batch(tmp_path, monkeypatch, caplog):
    """The poll loop is still building the first message; the others wait in its batch."""
    batch = [_message("M1", hasMedia=True, mediaType="image"), _message("M2"), _message("M3")]
    building = asyncio.Event()

    async def slow_download(self, data, msg_type):
        building.set()
        await asyncio.Event().wait()

    async with _Bridge() as bridge:
        bridge.queue = list(batch)
        with monkeypatch.context() as patched:
            patched.setattr(wa.WhatsAppAdapter, "_collect_bridge_media", slow_download)
            adapter, handled = _start(bridge, tmp_path)
            await building.wait()
            await (await _stop_gateway(adapter))()
        assert handled == []
        bridge.queue = []
        adapter, handled = _start(bridge, tmp_path)
        events = await _handled(handled, 2)
        assert sorted(line for e in events for line in e.text.split("\n")) == [m["body"] for m in batch]
        await adapter.disconnect()
    assert _errors(caplog) == []


@pytest.mark.asyncio
async def test_a_stop_keeps_messages_queued_behind_a_transcription(tmp_path, monkeypatch, caplog):
    """Per-chat ordered work: a voice note at the wake-word gate and the text waiting behind it."""
    group = {"isGroup": True, "chatId": "group-1@g.us"}
    batch = [_message("V1", "[ptt received]", hasMedia=True, mediaType="ptt", **group), _message("T1", **group)]
    transcribing = asyncio.Event()

    async def slow_transcription(self, data):
        transcribing.set()
        await asyncio.Event().wait()

    extra = {"require_mention": True, "mention_patterns": ["hermes"], "voice_mention_patterns": True}
    async with _Bridge() as bridge:
        bridge.queue = list(batch)
        with monkeypatch.context() as patched:
            patched.setattr(wa.WhatsAppAdapter, "_spoken_mention_clips", slow_transcription)
            adapter, _ = _start(bridge, tmp_path, **extra)
            await transcribing.wait()
            await (await _stop_gateway(adapter))()
        bridge.queue = []
        adapter, handled = _start(bridge, tmp_path)  # no mention gate now: both are for the bot
        events = await _handled(handled, 2)
        assert sorted(e.message_id for e in events) == ["T1", "V1"]
        await adapter.disconnect()
    assert _errors(caplog) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_a_stop_during_a_hand_over_keeps_only_what_the_gateway_had_not_accepted(tmp_path, monkeypatch, accepted):
    entered = asyncio.Event()

    async def stuck(self, event):
        event._gateway_accepted = accepted
        entered.set()
        await asyncio.Event().wait()

    async with _Bridge() as bridge:
        bridge.queue = [_message("M1", hasMedia=True, mediaType="image")]
        with monkeypatch.context() as patched:
            patched.setattr(wa.WhatsAppAdapter, "handle_message", stuck)
            adapter, _ = _start(bridge, tmp_path)
            await entered.wait()
            await (await _stop_gateway(adapter))()
        assert len(list((tmp_path / "wa").rglob("*.json"))) == (0 if accepted else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["never", "accepted late", "ignores the cancel", "full disk"])
async def test_a_stop_keeps_text_the_gateway_is_still_deciding_on(tmp_path, monkeypatch, caplog, ending):
    """A flushed text batch is shielded from the stop's cancel, so it can outlive the drain and the teardown."""
    entered, decide, results = asyncio.Event(), asyncio.Event(), []

    async def busy(event, session_key):
        entered.set()
        try:
            await decide.wait()
        except asyncio.CancelledError:
            if ending != "ignores the cancel":
                raise
            await asyncio.wait_for(decide.wait(), 10)  # bounded: a failing test still ends
        event._gateway_accepted = True
        results.append(event.text)
        return True

    if ending == "full disk":
        def full_disk(self, file_name, raw):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(wa.InboundHold, "_write", full_disk)

    spool, message = tmp_path / "wa" / "session-inbound", _message("M1")
    async with _Bridge() as bridge:
        bridge.queue = [message]
        adapter, handled = _start(bridge, tmp_path, text_batch_delay_seconds=0)
        source = adapter.build_source(chat_id=CHAT, user_id=CHAT)
        adapter._active_sessions[adapter._source_session_key(source)] = asyncio.Event()  # a turn is running
        adapter._busy_session_handler = busy
        await entered.wait()
        teardown = await _stop_gateway(adapter)
        # On disk before the drain goes on: a forced exit there cancels no task.
        assert len(list(spool.glob("*.json"))) == (0 if ending == "full disk" else 1)
        if ending == "accepted late":
            decide.set()
            await async_wait_until(lambda: not list(spool.glob("*.json")), what="copy of the accepted message removed")
        await teardown()
        assert len(list(spool.glob("*.json"))) == (1 if ending in ("never", "ignores the cancel") else 0)
        if ending == "ignores the cancel":
            decide.set()  # it finishes after the teardown, and takes its copy with it
            await async_wait_until(lambda: not list(spool.glob("*.json")), what="copy of the accepted message removed")

        # The same process connects again; what the old hand-over was waiting for happens now.
        bridge.queue = []
        adapter, handled = _start(bridge, tmp_path)
        decide.set()
        bridge.queue = [_message("NEW", chatId="group-1@g.us", isGroup=True)]
        events = await _handled(handled, 2 if ending == "never" else 1)
        assert sorted(e.message_id for e in events) == (["M1", "NEW"] if ending == "never" else ["NEW"])
        assert results == ([message["body"]] if ending in ("accepted late", "ignores the cancel") else [])
        assert list(spool.glob("*.json")) == []
        await adapter.disconnect()
    errors = _errors(caplog)
    if ending == "full disk":
        (line,) = errors
        assert "Lost 1 inbound WhatsApp message(s): could not be saved" in line
    else:
        assert errors == []


@pytest.mark.asyncio
async def test_a_message_polled_while_the_gateway_already_refuses_work_waits(tmp_path, fast):
    """The runner drains before it calls ``stop_inbound``; if it takes work again, so does the adapter."""
    async with _Bridge() as bridge:
        adapter, handled = _start(bridge, tmp_path)
        adapter.gateway_runner = SimpleNamespace(_draining=True, _stop_requested_by_signal=False)
        bridge.queue = [_message("M1")]
        await async_wait_until(lambda: list((tmp_path / "wa").rglob("*.json")), what="message spooled")
        assert handled == []
        adapter.gateway_runner = None
        assert [e.message_id for e in await _handled(handled, 1)] == ["M1"]
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_stop_that_cannot_save_or_collect_counts_the_loss(tmp_path, monkeypatch, caplog):
    def full_disk(self, file_name, raw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(wa.InboundHold, "_write", full_disk)
    async with _Bridge() as bridge:
        bridge.queue = [_message("M1"), _message("M2")]
        adapter, _ = _start(bridge, tmp_path, text_batch_delay_seconds=2)
        await async_wait_until(lambda: adapter._pending_text_batches, what="text held for merging")
    await adapter.disconnect()  # the bridge is gone as well
    lost, uncollected = _errors(caplog)
    assert "Lost 2 inbound WhatsApp message(s)" in lost
    assert "did not hand over its queue" in uncollected


@pytest.mark.asyncio
async def test_an_unreadable_saved_message_is_counted_and_does_not_stop_the_connection(tmp_path, caplog):
    spool = tmp_path / "wa" / "session-inbound"
    spool.mkdir(parents=True)
    (spool / "0001.json").write_text('{"messageId": "M0", "body": "' + SECRET, encoding="utf-8")
    async with _Bridge() as bridge:
        bridge.queue = [_message("M1")]
        adapter, handled = _start(bridge, tmp_path)
        assert [e.message_id for e in await _handled(handled, 1)] == ["M1"]
        await adapter.disconnect()
    (line,) = _errors(caplog)
    assert "Lost 1 inbound WhatsApp message(s)" in line


@pytest.mark.asyncio
async def test_what_the_bridge_dropped_is_logged_once_with_its_count(tmp_path, fast, caplog):
    async with _Bridge() as bridge:
        bridge.queue, bridge.dropped, bridge.unread, bridge.fail_next = [_message("M1")], 7, 2, 1
        adapter, handled = _start(bridge, tmp_path)
        # The first response never arrives: its message and its counts come with the retry.
        assert [e.message_id for e in await _handled(handled, 1)] == ["M1"]
        seen = bridge.ids
        await async_wait_until(lambda: bridge.ids > seen + 3, what="more polls")
        await adapter.disconnect()
    dropped, unread = _errors(caplog)
    assert "Lost 7 inbound WhatsApp message(s): the bridge's queue was full" in dropped
    assert "Lost 2 inbound WhatsApp message(s): the bridge could not read them" in unread


@pytest.mark.asyncio
async def test_one_failing_message_does_not_take_its_batch_with_it(tmp_path, fast, monkeypatch, caplog):
    handle = wa.WhatsAppAdapter.handle_message

    async def failing(self, event):
        if event.message_id == "BAD":
            raise RuntimeError(f"cannot handle {event.text}")
        await handle(self, event)

    monkeypatch.setattr(wa.WhatsAppAdapter, "handle_message", failing)
    photo = {"hasMedia": True, "mediaType": "image"}  # dispatched by the poll loop itself, not a flush task
    async with _Bridge() as bridge:
        bridge.queue = [_message("G1", **photo), _message("BAD", **photo),
                        _message("G2", **{**photo, "chatId": "15550002222-2@s.whatsapp.net"})]
        adapter, handled = _start(bridge, tmp_path)
        assert sorted(e.message_id for e in await _handled(handled, 2)) == ["G1", "G2"]
        poll = adapter._poll_task
        poll.cancel()
        await asyncio.wait({poll}, timeout=5)
        assert poll.done(), "a cancel no longer stops the poll loop"
        await adapter.disconnect()
    (line,) = _errors(caplog)
    assert "Lost 1 inbound WhatsApp message(s): RuntimeError" in line


@pytest.mark.asyncio
async def test_a_message_that_fails_before_its_hand_over_does_not_take_its_batch_with_it(
        tmp_path, fast, monkeypatch, caplog):
    enqueue = wa.WhatsAppAdapter._enqueue_text_event

    def failing(self, event):
        if event.message_id == "BAD":
            raise ValueError(f"cannot merge {event.text}")
        enqueue(self, event)

    monkeypatch.setattr(wa.WhatsAppAdapter, "_enqueue_text_event", failing)
    async with _Bridge() as bridge:
        bridge.queue = [_message("G1"), _message("BAD"), _message("G2", chatId="15550002222-2@s.whatsapp.net")]
        adapter, handled = _start(bridge, tmp_path, text_batch_delay_seconds=0)
        assert sorted(e.message_id for e in await _handled(handled, 2)) == ["G1", "G2"]
        await adapter.disconnect()
    (line,) = _errors(caplog)
    assert "Lost 1 inbound WhatsApp message(s): ValueError" in line


@pytest.mark.asyncio
async def test_a_failing_text_batch_counts_every_message_in_it(tmp_path, monkeypatch, caplog):
    async def failing(self, event):
        raise RuntimeError(event.text)

    monkeypatch.setattr(wa.WhatsAppAdapter, "handle_message", failing)
    async with _Bridge() as bridge:
        bridge.queue = [_message("M1"), _message("M2")]
        adapter, _ = _start(bridge, tmp_path, text_batch_delay_seconds=0.05)
        await async_wait_until(lambda: _errors(caplog), what="loss logged")
        await adapter.disconnect()
    (line,) = _errors(caplog)
    assert "Lost 2 inbound WhatsApp message(s): RuntimeError" in line


@pytest.mark.asyncio
async def test_malformed_messages_are_counted_and_ignored_ones_are_not(tmp_path, fast, caplog):
    async with _Bridge() as bridge:
        bridge.queue = [
            _message("G1"),
            SECRET, None,                                             # not message objects
            _message("BAD1", hasMedia=True, mediaType="image", mediaUrls=[5]),  # fails while it is built
            _message("BAD2", event=[]),                               # odd, but readable
            _message("IGNORED", chatId="status@broadcast"),           # dropped by policy
            _message("G2", chatId="15550002222-2@s.whatsapp.net"),
        ]
        adapter, handled = _start(bridge, tmp_path)
        await _handled(handled, 2)
        text = "\n".join(e.text for e in handled)
        assert "G1" in text and "G2" in text and "IGNORED" not in text and "BAD1" not in text
        await adapter.disconnect()
    not_objects, unbuilt = _errors(caplog)
    assert "Lost 2 inbound WhatsApp message(s): not a message object" in not_objects
    assert "Lost 1 inbound WhatsApp message(s): AttributeError" in unbuilt


@pytest.mark.asyncio
async def test_a_bridge_left_running_keeps_its_queue_and_serves_nothing_twice(tmp_path, fast):
    async with _Bridge() as bridge:
        bridge.queue = [_message("M1")]
        adapter, handled = _start(bridge, tmp_path, owned=False)
        await _handled(handled, 1)
        await adapter.disconnect()
        assert bridge.final_polls == 0 and bridge.queue == []
        bridge.queue = [_message("M2")]
        adapter, handled = _start(bridge, tmp_path, owned=False)
        assert [e.message_id for e in await _handled(handled, 1)] == ["M2"]
        await adapter.disconnect()
