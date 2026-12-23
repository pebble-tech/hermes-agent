"""The adapter door asks ``resolve_session_partition`` before a message has a session key, and a
callback that gives no usable answer never leaves the message in the unpartitioned conversation."""

import asyncio
import contextlib
import functools
import json
import threading
import types

import pytest

from gateway import session_partition
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key
from hermes_cli.plugins import get_plugin_manager
from session_keys import ERROR_PARTITION, session_key_partition
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_pre_gateway_dispatch_relay_reader import _acked, _inbound, _relay
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


class _Adapter(BasePlatformAdapter):
    """Records the key each message starts under instead of running it."""

    def __init__(self):
        super().__init__(PlatformConfig(enabled=True), Platform.TELEGRAM)
        self.started = []

    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True)

    async def get_chat_info(self, chat_id):
        return {}

    def _start_session_processing(self, event, session_key, **_kwargs):
        self.started.append((event.text, session_key))
        return True


@pytest.fixture
def hooks():
    manager = get_plugin_manager()
    manager._discovered = manager._sweep_finished = True
    return manager._hooks.setdefault("resolve_session_partition", [])


@pytest.fixture
def adapter():
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    adapter = _Adapter()
    adapter.set_message_handler(lambda event: None)
    adapter._session_partition_fn = functools.partial(session_partition.settle_session_partition, runner)
    return adapter


def _event(text="hi", chat_id="42", **fields):
    return MessageEvent(text=text, source=SessionSource(
        platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="dm", user_id="7"), **fields)


async def _partition(adapter, event):
    await adapter.handle_message(event)
    (_text, key), = adapter.started[-1:]
    assert build_session_key(event.source) == key  # every later reader derives the same key
    return session_key_partition(key)


def _raise(**_kwargs):
    raise RuntimeError("backend down")


async def _raise_async(event):
    raise RuntimeError("backend down")


async def _cancelled(event):
    raise asyncio.CancelledError


async def _never(event):
    await asyncio.Event().wait()


_blocked = threading.Event()


@pytest.mark.asyncio
@pytest.mark.parametrize("callbacks, expected", [
    ([lambda event: "a"], "a"),
    ([lambda event: None], None),
    ([lambda event: None, lambda event: "a", lambda event: "a"], "a"),
    ([lambda event: "a", lambda event: "b"], ERROR_PARTITION),
    ([lambda event: "not a token"], ERROR_PARTITION),
    ([lambda event: ""], ERROR_PARTITION),
    ([lambda event: ERROR_PARTITION], ERROR_PARTITION),
    ([lambda event: {"partition": "a"}], ERROR_PARTITION),
    ([lambda event: "a", _raise], ERROR_PARTITION),
    ([_raise_async], ERROR_PARTITION),
    ([_cancelled], ERROR_PARTITION),
    ([_never], ERROR_PARTITION),
    ([lambda event: _blocked.wait(30) and None], ERROR_PARTITION),
], ids=["token", "none", "agree", "conflict", "invalid", "empty", "reserved", "dict", "one-raises",
        "async-raises", "cancelled", "async-hangs", "sync-hangs"])
async def test_only_an_answer_of_none_means_unpartitioned(adapter, hooks, monkeypatch, callbacks, expected):
    monkeypatch.setattr(session_partition, "RESOLVE_TIMEOUT_SECONDS", 0.3)
    _blocked.clear()
    hooks.extend(callbacks)
    try:
        assert await _partition(adapter, _event()) == expected
    finally:
        _blocked.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["plugins still loading", "the ledger"])
async def test_the_budget_covers_what_comes_before_the_question(adapter, hooks, monkeypatch, held):
    monkeypatch.setattr(session_partition, "RESOLVE_TIMEOUT_SECONDS", 0.3)
    hooks.append(lambda event: "a")
    release, manager = threading.Event(), get_plugin_manager()
    if held == "the ledger":
        monkeypatch.setattr(session_partition, "_committed_partition", lambda *_: release.wait(30) and (False, None))
        lock = contextlib.nullcontext()
    else:
        monkeypatch.setattr(manager, "_sweep_finished", False)
        lock = manager._discovery_lock
    locked = threading.Event()

    def hold():
        with lock:
            locked.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert locked.wait(5)
        assert await asyncio.wait_for(_partition(adapter, _event()), 10) == ERROR_PARTITION
    finally:
        release.set()
        holder.join(5)


@pytest.mark.asyncio
async def test_without_a_plugin_the_door_never_yields_and_leaves_the_event_alone(adapter, hooks):
    event = _event()
    source, before = event.source, event.source.to_dict()
    door = adapter.handle_message(event)
    with pytest.raises(StopIteration):  # it ran to its end in one step
        door.send(None)
    assert event.source is source and source.to_dict() == before
    assert adapter.started == [("hi", "agent:main:telegram:dm:42")]


@pytest.mark.asyncio
async def test_a_reused_source_is_asked_about_for_every_message_and_a_replayed_event_once(adapter, hooks):
    answers = iter(["a", "b", None, "never asked"])
    hooks.append(lambda event: next(answers))
    first, second, third = _event(), _event(), _event()
    second.source = third.source = first.source  # an adapter that keeps one source object per chat
    assert [await _partition(adapter, event) for event in (first, second, third)] == ["a", "b", None]
    assert await _partition(adapter, third) is None


@pytest.mark.asyncio
async def test_a_wake_for_a_session_is_not_asked_about(adapter, hooks):
    hooks.append(lambda event: "b")  # the chat has moved on to b
    unpartitioned = "agent:main:telegram:dm:42"
    assert await _partition(adapter, _event(internal=True)) is None
    assert await _partition(adapter, _event(metadata={"gateway_session_key": unpartitioned})) is None
    wake = _event(internal=True)
    wake.source.session_partition = "a"
    assert await _partition(adapter, wake) == "a"


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_goes", [False, True])
async def test_a_slow_answer_keeps_its_chats_order_and_holds_no_other_chat(adapter, hooks, plugin_goes):
    asked, release = asyncio.Event(), asyncio.Event()

    async def resolve(event):
        if event.text == "slow":
            asked.set()
            await release.wait()
        return "a"

    hooks.append(resolve)
    slow = asyncio.create_task(adapter.handle_message(_event("slow")))
    await asked.wait()
    if plugin_goes:
        hooks.clear()
    after = asyncio.create_task(adapter.handle_message(_event("after")))
    await asyncio.wait_for(adapter.handle_message(_event("other", chat_id="43")), 5)
    assert [text for text, _key in adapter.started] == ["other"]
    release.set()
    await asyncio.gather(slow, after)
    assert [text for text, _key in adapter.started] == ["other", "slow", "after"]


@pytest.mark.asyncio
async def test_a_busy_conversation_holds_only_its_own_next_message(adapter, hooks):
    """The adapter's own busy path, which serves a runner without a session authority."""
    adapter._start_session_processing = types.MethodType(BasePlatformAdapter._start_session_processing, adapter)
    hooks.append(lambda event: event.text[0])
    running, release = [], asyncio.Event()

    async def handler(event):
        running.append(event.text)
        if event.text == "a1":
            await release.wait()

    adapter.set_message_handler(handler)
    await adapter.handle_message(_event("a1"))
    await async_wait_until(lambda: running == ["a1"])
    await adapter.handle_message(_event("a2"))
    await adapter.handle_message(_event("b1"))
    await async_wait_until(lambda: "b1" in running)
    assert running == ["a1", "b1"]
    assert {session_key_partition(key): event.text for key, event in adapter._pending_messages.items()} == {"a": "a2"}
    release.set()
    await async_wait_until(lambda: running == ["a1", "b1", "a2"])


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_a_relay_frame_cannot_choose_a_partition_and_a_resend_keeps_its_own(
        tmp_path, monkeypatch, hooks, caplog, registered):
    answers = iter(["a", "b"])  # the chat moved on to b before the connector sent the frame again
    # The last resend finds no plugin: it failed to load after a restart, say.
    if registered:
        hooks.append(lambda event: next(answers))
    async with _relay(tmp_path, monkeypatch) as (_, ws, outgoing, authority, _tasks):
        frame = _inbound("m1")
        frame["source"] |= {"session_partition": "evil", "session_partition_settled": True}
        for sent in (1, 2, 3):
            if sent == 3:
                hooks.clear()
            await ws.send(json.dumps({"type": "inbound", "event": frame, "bufferId": "m1"}) + "\n")
            await async_wait_until(lambda: _acked(outgoing).count("m1") == sent, timeout=10)
        keys = [row["session_key"] for row in raw_holder(authority.persistence)._read_all(
            "SELECT s.session_key FROM session_admissions a JOIN sessions s ON s.id = a.target_session_id")]
        assert [session_key_partition(key) for key in keys] == ["a" if registered else None]
        assert "admission_conflict" not in caplog.text  # a refused resend is acknowledged too
