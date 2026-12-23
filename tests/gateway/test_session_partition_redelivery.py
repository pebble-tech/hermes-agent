"""A provider's redelivery is the message it already sent: it goes to the conversation that holds it,
whatever a plugin says now, and matches its row there instead of running again or being refused."""

import asyncio
import hashlib
import hmac
import json
import logging
import threading

import pytest
import pytest_asyncio

from gateway import session_partition
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.platforms.webhook import WebhookAdapter
from gateway.session_authority import initialize_session_authority
from hermes_cli.plugins import get_plugin_manager
from hermes_constants import get_hermes_home
from session_keys import session_key_partition
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_native_redelivery_after_restart import _gateway, _wire
from tests.gateway.test_pre_gateway_dispatch_relay_reader import _relay
from tests.waiting import async_wait_until


@pytest.fixture
def hooks():
    manager = get_plugin_manager()
    manager._discovered = manager._sweep_finished = True
    return manager._hooks


def _rows(authority):
    """``(partition, request id, admission id)`` of every admission, in order."""
    return [(session_key_partition(row["session_key"]), row["request_id"], row["admission_id"])
            for row in raw_holder(authority.persistence)._read_all(
                "SELECT s.session_key, a.request_id, a.admission_id FROM session_admissions a "
                "JOIN sessions s ON s.id = a.target_session_id ORDER BY a.seq")]


@pytest_asyncio.fixture
async def chat(tmp_path, monkeypatch):
    """A direct adapter on a real gateway: ``deliver`` returns the rows and what the chat was sent."""
    runner, adapter, sent, _calls = await _gateway(tmp_path, monkeypatch)
    authority = await initialize_session_authority(runner, profile_id=str(get_hermes_home()), instance_id="owner")
    _wire(runner, adapter)

    async def deliver(text="hello", **fields):
        already = len(sent)
        source = adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
        await adapter.handle_message(MessageEvent(text=text, source=source, message_id="m1", **fields))
        await async_wait_until(lambda: not adapter._background_tasks and not adapter._session_tasks, timeout=20)
        return [row[:2] for row in _rows(authority)], sent[already:]

    yield deliver
    runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("fields, request_id", [
    ({}, "m1"), ({"text": "/queue hello"}, "m1"), ({"edit_revision": "v2"}, "m1:edit:v2")],
    ids=["message", "queue command", "edit"])
@pytest.mark.parametrize("now", ["another answer", "no plugin", "ledger too slow for the door"])
async def test_a_redelivery_stays_where_the_message_was_first_admitted(
        chat, hooks, monkeypatch, fields, request_id, now):
    answers = ["b"]
    hooks["resolve_session_partition"] = [lambda event: answers[-1]]
    rows, replies = await chat(**fields)
    assert rows == [("b", request_id)] and "the answer" in replies
    answers.append("c")
    release = threading.Event()
    if now == "no plugin":
        hooks["resolve_session_partition"].clear()
    elif now != "another answer":
        monkeypatch.setattr(session_partition, "RESOLVE_TIMEOUT_SECONDS", 0.2)
        monkeypatch.setattr(session_partition, "_committed_partition", lambda *_: release.wait(30) and (False, None))
    try:
        assert await chat(**fields) == (rows, [])
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_new_revision_of_an_edit_is_asked_about(chat, hooks):
    answers = iter(["b", "c"])
    hooks["resolve_session_partition"] = [lambda event: next(answers)]
    await chat(edit_revision="v2")
    rows, _ = await chat(text="hello again", edit_revision="v3")
    assert rows == [("b", "m1:edit:v2"), ("c", "m1:edit:v3")]


@pytest.mark.asyncio
async def test_a_message_two_conversations_hold_gets_no_third_row(chat, hooks, monkeypatch):
    answers = iter(["b", "c"])
    hooks["resolve_session_partition"] = [lambda event: next(answers)]
    await chat()
    with monkeypatch.context() as older:  # a version that did not look the message up admitted it twice
        older.setattr(session_partition, "admitted_partition", lambda *_: (False, None))
        rows, _ = await chat()
    assert rows == [("b", "m1"), ("c", "m1")]
    hooks["resolve_session_partition"].clear()
    assert await chat() == (rows, [])


@pytest.mark.asyncio
async def test_a_rewritten_webhook_delivery_is_a_duplicate_after_the_plugin_is_gone(
        tmp_path, monkeypatch, hooks, caplog):
    hooks["resolve_session_partition"] = [lambda event: "b"]
    hooks["pre_gateway_dispatch"] = [lambda event, **_: {"action": "rewrite", "text": "rewritten " + event.text}]
    body = json.dumps({"text": "deploy finished"}).encode()
    signature = "sha256=" + hmac.new(b"fixture-secret", body, hashlib.sha256).hexdigest()
    async with _relay(tmp_path, monkeypatch) as (relay, _ws, _outgoing, authority, _tasks):  # its rows stay queued
        adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
            "host": "127.0.0.1", "port": 0, "secret": "fixture-secret", "routes": {"fixture": {"prompt": "{text}"}}}))
        runner = adapter.gateway_runner = relay.gateway_runner
        runner.adapters[Platform.WEBHOOK] = adapter
        runner._wire_adapter_handlers(adapter)
        assert await adapter.connect()

        async def post():
            import aiohttp
            port = next(iter(adapter._runner.sites))._server.sockets[0].getsockname()[1]
            async with aiohttp.ClientSession() as client, client.post(
                    f"http://127.0.0.1:{port}/webhooks/fixture", data=body,
                    headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": signature}) as response:
                return response.status, (await response.json())["status"]

        try:
            assert await post() == (202, "accepted")
            rows = _rows(authority)
            assert [row[0] for row in rows] == ["b"]
            adapter._seen_deliveries.clear()  # as after a restart
            hooks["resolve_session_partition"].clear()
            with caplog.at_level(logging.WARNING):
                assert await post() == (200, "duplicate")
            assert _rows(authority) == rows and "admission_conflict" not in caplog.text
        finally:
            await adapter.disconnect()
