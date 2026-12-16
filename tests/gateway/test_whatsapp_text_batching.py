"""Text-debounce batching for the WhatsApp adapter (issue #35301).

WhatsApp delivers rapid multi-message bursts (forwarded batches, paste-splits)
individually.  Without debounce each fragment triggers a separate agent
invocation, wasting tokens and flooding the user with reply fragments.  This
mirrors the Telegram/WeCom/Feishu pattern.

Batch delays are read from ``config.extra`` (config.yaml), not env vars.
"""

import asyncio
import logging
from unittest.mock import AsyncMock

from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from plugins.platforms.whatsapp.adapter import WhatsAppAdapter
from gateway.session import SessionSource
from tests.waiting import async_wait_until


def _make_adapter(**extra):
    base = {"session_name": "test"}
    base.update(extra)
    return WhatsAppAdapter(PlatformConfig(enabled=True, extra=base))


def _event(text):
    src = SessionSource(
        platform=Platform.WHATSAPP,
        chat_id="chat123",
        chat_type="dm",
        user_id="user1",
        user_name="tester",
    )
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=src)


def test_batch_delays_overridden_via_config_extra():
    adapter = _make_adapter(
        text_batch_delay_seconds="1.5",
        text_batch_split_delay_seconds=3,
    )
    assert adapter._text_batch_delay_seconds == 1.5
    assert adapter._text_batch_split_delay_seconds == 3.0


def test_invalid_config_value_falls_back_to_default():
    adapter = _make_adapter(
        text_batch_delay_seconds="garbage",
        text_batch_split_delay_seconds=-3,
    )
    default = _make_adapter()
    assert adapter._text_batch_delay_seconds == default._text_batch_delay_seconds
    assert adapter._text_batch_split_delay_seconds == default._text_batch_split_delay_seconds


def test_shared_group_senders_get_separate_batches_same_sender_coalesces():
    """With ``group_sessions_per_user: false`` the group is one session, yet each member's text
    stays in its own batch under its own source while one member's burst still coalesces."""
    async def run():
        adapter = _make_adapter(group_sessions_per_user=False, text_batch_delay_seconds=0.05)
        adapter.handle_message = AsyncMock()

        def group_event(text, user_id):
            return MessageEvent(text=text, message_type=MessageType.TEXT, source=SessionSource(
                platform=Platform.WHATSAPP, chat_id="shared@g.us", chat_type="group", user_id=user_id))

        adapter._enqueue_text_event(group_event("from Alice", "15550000001@s.whatsapp.net"))
        adapter._enqueue_text_event(group_event("from Bob", "15550000002@s.whatsapp.net"))
        adapter._enqueue_text_event(group_event("Alice again", "15550000001@s.whatsapp.net"))
        await async_wait_until(lambda: not adapter._pending_text_batches and not adapter._pending_text_batch_tasks,
                               what="text batches flushed")
        return sorted((c.args[0].source.user_id, c.args[0].text) for c in adapter.handle_message.call_args_list)

    assert asyncio.run(run()) == [("15550000001@s.whatsapp.net", "from Alice\nAlice again"),
                                  ("15550000002@s.whatsapp.net", "from Bob")]


def test_shared_group_flush_info_log_omits_member_phone(caplog):
    """The batch key carries the member's JID in a shared group; INFO lines name it only by digest."""
    async def run():
        adapter = _make_adapter(group_sessions_per_user=False, text_batch_delay_seconds=0.05)
        adapter.handle_message = AsyncMock()
        adapter._enqueue_text_event(MessageEvent(text="hi", message_type=MessageType.TEXT, source=SessionSource(
            platform=Platform.WHATSAPP, chat_id="shared@g.us", chat_type="group", user_id="15550000001@s.whatsapp.net")))
        await async_wait_until(lambda: adapter.handle_message.call_count == 1, what="text batch flushed")

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    info = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("Flushing text batch" in line for line in info)
    assert not [line for line in info if "15550000001" in line]


def _flush_all(adapter, *events):
    """Enqueue ``events`` as one burst and return every event the adapter dispatched."""
    async def run():
        adapter.handle_message = AsyncMock()
        for event in events:
            adapter._enqueue_text_event(event)
        await async_wait_until(lambda: not adapter._pending_text_batches and not adapter._pending_text_batch_tasks,
                               what="text batches flushed")
        return [c.args[0] for c in adapter.handle_message.call_args_list]
    return asyncio.run(run())


def _raw_event(text, message_id):
    event = _event(text)
    event.message_id, event.raw_message = message_id, {"id": message_id, "body": text}
    return event


def test_batched_burst_keeps_every_raw_message_in_arrival_order():
    """A plugin that stores every inbound message sees each one a batch absorbed, not only the first."""
    adapter = _make_adapter(text_batch_delay_seconds=0.05)
    first, second, third = _raw_event("one", "m1"), _raw_event("two", "m2"), _raw_event("three", "m3")

    [batch] = _flush_all(adapter, first, second, third)

    assert batch.text == "one\ntwo\nthree"
    assert batch.raw_message == {"id": "m1", "body": "one"}
    assert batch.message_id == "m1"
    assert batch.raw_messages == [first.raw_message, second.raw_message, third.raw_message]
    assert batch.message_ids == ["m1", "m2", "m3"]


def test_single_message_event_carries_no_batched_raw_messages():
    """An event that absorbed nothing keeps the old shape: ``raw_message`` alone, lists empty."""
    adapter = _make_adapter(text_batch_delay_seconds=0.05)

    [event] = _flush_all(adapter, _raw_event("only", "m1"))

    assert (event.text, event.message_id, event.raw_message) == ("only", "m1", {"id": "m1", "body": "only"})
    assert event.raw_messages == [] and event.message_ids == []


def test_batched_edit_is_not_taken_for_a_redelivery():
    """An edit re-sends its message's id with new content; a plugin still sees both versions."""
    adapter = _make_adapter(text_batch_delay_seconds=0.05)
    first, edit = _raw_event("ten units", "m1"), _raw_event("twelve units", "m1")
    edit.edit_revision = "u2"

    [batch] = _flush_all(adapter, first, edit)

    assert batch.raw_messages == [first.raw_message, edit.raw_message]
    assert batch.message_ids == ["m1", "m1"]
