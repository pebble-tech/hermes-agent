"""Nothing that finds a session by its chat hands one partition's conversation to another, and the
unpartitioned conversation counts as one of them, both ways."""

import asyncio
import json
import re
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cron import scheduler_delivery
from cron.job_args import _origin_from_env
from cron.scheduler_prompt import run_mirror
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.mirror import mirror_to_session
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, SessionStore, build_session_key
from gateway.session_context import clear_session_vars, set_session_vars
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from session_keys import session_key_partition
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.test_loop_command import _make_runner
from tests.gateway.test_resume_dm_topic_scope import _runner

CHAT = "42"
HOME_KEY = "agent:main:telegram:dm:42"


def _source(partition=None, *, platform=Platform.TELEGRAM, **fields):
    return SessionSource(platform=platform, chat_id=CHAT, chat_type="dm", user_id="7", **fields,
                         session_partition=partition)


# ── recovery after the routing index is gone ────────────────────────────────


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """A gateway's session store over one state.db; each call is a restart that lost its routing index."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def start():
        db = storage_handle(tmp_path)
        raw_holder(db)._execute_write(lambda conn: conn.execute("DELETE FROM gateway_routing"))
        for stale in tmp_path.glob("sessions/sessions.json"):
            stale.unlink()
        return SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())

    return start


def _talk(store, partition):
    entry = store.get_or_create_session(_source(partition))
    seed_messages(storage_handle(store.sessions_dir.parent), entry.session_id, {"role": "user", "content": f"canary {partition}"})
    return entry.session_id


@pytest.mark.parametrize("had, asks", [(None, "b"), ("a", "b"), ("a", None)])
def test_recovery_never_adopts_another_partitions_session(boot, had, asks):
    other = _talk(boot(), had)
    assert boot().get_or_create_session(_source(asks)).session_id != other
    assert boot().get_or_create_session(_source(had)).session_id == other  # its own still finds it


def test_a_partition_neither_hides_nor_resets_the_unpartitioned_conversation(boot):
    store = boot()
    home = _talk(store, None)
    _talk(store, "b")
    store.reset_session(HOME_KEY + ":~partition=b")
    # Rows under an older spelling of the key are found by the chat alone, where the partition must fence.
    raw_holder(storage_handle(store.sessions_dir.parent))._execute_write(lambda conn: conn.execute(
        "UPDATE sessions SET session_key = replace(session_key, 'agent:main:', 'agent:main:old:')"))
    assert boot().get_or_create_session(_source()).session_id == home


def test_a_session_stored_before_partitions_existed_goes_on(boot, tmp_path):
    seed_session(storage_handle(tmp_path), "20251201_090000_aaaaaaaa", "telegram", user_id="7",
                 session_key="agent:main:telegram:dm:42", chat_id="42", chat_type="dm",
                 origin_json='{"platform": "telegram", "chat_id": "42", "chat_name": null, "chat_type": "dm", '
                             '"user_id": "7", "user_name": null, "thread_id": null, "chat_topic": null}')
    seed_messages(storage_handle(tmp_path), "20251201_090000_aaaaaaaa", {"role": "user", "content": "old"})
    assert boot().get_or_create_session(_source("b")).session_id != "20251201_090000_aaaaaaaa"
    assert boot().get_or_create_session(_source()).session_id == "20251201_090000_aaaaaaaa"


# ── /resume and Telegram topics ─────────────────────────────────────────────


def _row(db, sid, source, **fields):
    seed_session(db, sid, source.platform.value, title=f"Work {sid}", user_id=source.user_id, chat_id=source.chat_id,
                 chat_type="dm", thread_id=source.thread_id, session_key=build_session_key(source), **fields)
    seed_messages(db, sid, {"role": "user", "content": f"canary {sid}"})


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, threads", [
    (Platform.TELEGRAM, (None, None)), (Platform.TELEGRAM, ("topic-a", "topic-b")), (Platform.MATRIX, (None, None))])
async def test_resume_lists_and_opens_only_the_callers_partition(tmp_path, platform, threads):
    db = storage_handle(tmp_path)
    sources = {sid: _source(partition, platform=platform, thread_id=threads[0])
               for sid, partition in (("home", None), ("in-a", "a"), ("in-b", "b"))}
    for sid, source in sources.items():
        _row(db, sid, source)
    for sid, source in sources.items():
        caller = _source(source.session_partition, platform=platform, thread_id=threads[1])
        runner = _runner(db, caller)
        runner._gateway_session_origin_for_id = sources.get if platform is Platform.MATRIX else lambda _sid: None
        listing = await runner._handle_resume_command(MessageEvent(text="/resume", source=caller))
        assert set(re.findall(r"Work (home|in-a|in-b)", listing)) <= {sid}
        for target in sources:
            runner.async_session_store.switch_session.reset_mock()
            command = "/resume --cross-room " if platform is Platform.MATRIX else "/resume "
            await runner._handle_resume_command(MessageEvent(text=command + target, source=caller))
            assert runner.async_session_store.switch_session.await_count == (target == sid), (sid, target)


@pytest.mark.asyncio
async def test_resume_refuses_a_live_session_of_another_partition(tmp_path):
    db = storage_handle(tmp_path)
    _row(db, "in-a", _source("a", thread_id="topic-a"))
    for partition, allowed in ((None, False), ("b", False), ("a", True)):
        caller = _source(partition, thread_id="topic-b")
        runner = _runner(db, caller)
        runner._gateway_session_origin_for_id = lambda _sid: _source("a", thread_id="topic-a")
        assert await runner._resume_target_allowed(caller, "in-a") is allowed


@pytest.mark.asyncio
async def test_a_compaction_continuation_is_as_closed_as_the_session_it_continues(tmp_path):
    db = storage_handle(tmp_path)
    _row(db, "in-a", _source("a"))
    db.lineage.publish_compression_child(
        "in-a", CompressionChild(session_id="in-a-2", source="telegram"),
        [NewMessage(role="user", content="summary")], require_compression_lease=False)
    for partition in (None, "b", "a"):
        caller = _source(partition)
        assert await _runner(db, caller)._resume_target_allowed(caller, "in-a-2") is (partition == "a")


# ── deliveries recorded in a session ────────────────────────────────────────


@pytest.fixture
def chat_db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = storage_handle(tmp_path)
    for sid, partition in (("home", None), ("in-a", "a"), ("in-b", "b"), ("in-error", "_error")):
        _row(db, sid, _source(partition))
    return db


def _recorded(db, text):
    return {sid for sid in ("home", "in-a", "in-b", "in-error") if text in json.dumps(transcript_rows(db, sid))}


def test_a_mirror_reaches_only_the_partition_it_names(chat_db):
    for named, reached in ((None, {"home"}), ("a", {"in-a"}), ("c", set()), ("not a token", set()), ("_error", set())):
        text = f"note for {named}"
        assert mirror_to_session("telegram", CHAT, text, session_partition=named) is bool(reached)
        assert _recorded(chat_db, text) == reached


def test_a_mirror_never_finds_the_error_partition_in_the_old_index(chat_db, tmp_path):
    """``sessions.json`` is read when state.db names no session, without that lookup's own guard."""
    index = tmp_path / "sessions" / "sessions.json"
    index.parent.mkdir(exist_ok=True)
    index.write_text(json.dumps({sid: {"session_id": sid, "origin": {
        "platform": "telegram", "chat_id": CHAT, "user_id": "7", "session_partition": partition}}
        for sid, partition in (("in-a", "old"), ("in-error", "_error"))}))
    for named, reached in (("old", {"in-a"}), ("_error", set())):
        assert mirror_to_session("telegram", CHAT, f"note for {named}", session_partition=named) is bool(reached)
        assert _recorded(chat_db, f"note for {named}") == reached


@pytest.mark.parametrize("named, reached", [("a", {"in-a"}), ("_error", set())])
def test_a_tools_message_is_never_recorded_in_the_error_partitions_conversation(chat_db, named, reached):
    from gateway.outbound.send import send_message_tool

    config = MagicMock(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="t")})
    with patch("gateway.config.load_gateway_config", return_value=config), \
         patch("gateway.outbound.send._send_to_platform", new=AsyncMock(return_value={"success": True})):
        send_message_tool({"target": f"telegram:{CHAT}", "message": "a tool's note", "session_partition": named})
    assert _recorded(chat_db, "a tool's note") == reached


@pytest.mark.parametrize("argv, reached", [([], {"home"}), (["--session-partition", "b"], {"in-b"})])
def test_hermes_send_records_in_the_partition_it_names(chat_db, argv, reached, capsys):
    import argparse

    from hermes_cli.send_cmd import cmd_send, register_send_subparser

    parser = argparse.ArgumentParser()
    register_send_subparser(parser.add_subparsers())
    args = parser.parse_args(["send", "--to", f"telegram:{CHAT}", *argv, "sent by a script"])
    config = MagicMock(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="t")})
    with patch("gateway.config.load_gateway_config", return_value=config), \
         patch("hermes_cli.send_cmd._load_hermes_env"), \
         patch("gateway.outbound.send._send_to_platform", new=AsyncMock(return_value={"success": True})), \
         pytest.raises(SystemExit) as done:
        cmd_send(args)
    assert done.value.code == 0, capsys.readouterr()
    assert _recorded(chat_db, "sent by a script") == reached


def _deliver(job):  # the standalone path; the live one is ``test_a_live_flat_delivery_...`` below
    config = MagicMock(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="t")})
    with patch("gateway.config.load_gateway_config", return_value=config), \
         patch("gateway.outbound.send._send_to_platform", new=AsyncMock(return_value={"success": True})):
        assert scheduler_delivery._deliver_result(job, "the report") is None


@pytest.mark.parametrize("made_in, script_said, reached", [
    (None, None, {"home"}),
    ("a", None, {"in-a"}),
    ("a", '{"wakeAgent": true, "session_partition": "b"}', {"in-b"}),
    ("a", '{"session_partition": null}', {"home"}),
    ("a", '{"session_partition": "not a token"}', set()),
    ("a", '{"attach_to_session": false}', set()),
    (None, 'log line\n{"attach_to_session": true}\n', {"home"}),
])
def test_a_cron_delivery_is_recorded_where_the_job_was_made_or_its_script_says(
        chat_db, made_in, script_said, reached):
    tokens = set_session_vars(platform="telegram", chat_id=CHAT, user_id="7",
                              session_key=build_session_key(_source(made_in)))
    try:
        origin = _origin_from_env()
    finally:
        clear_session_vars(tokens)
    assert ("session_partition" in origin) is (made_in is not None)
    job = {"id": "j", "name": "report", "deliver": "origin", "origin": json.loads(json.dumps(origin)),
           "attach_to_session": True}
    if said := run_mirror(script_said):
        job["_run_mirror"] = said
    _deliver(job)
    assert _recorded(chat_db, "the report") == reached


@pytest.mark.parametrize("script_said, reached", [
    (None, {"a"}), ('{"attach_to_session": false}', set()), ('{"session_partition": "not a token"}', set())])
def test_a_live_flat_delivery_seeds_no_session_for_a_run_that_asked_for_none(
        tmp_path, monkeypatch, script_said, reached):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = storage_handle(tmp_path)

    class Live:
        platform, supports_inchannel_continuable = Platform.SLACK, True
        _session_store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())

        async def send(self, chat_id, content, metadata=None, **_kwargs):
            return SendResult(success=True, message_id="1700000000.1")

    job = {"id": "j", "name": "report", "deliver": "origin", "_run_mirror": run_mirror(script_said), "origin": {
        "platform": "slack", "chat_id": "D1", "chat_type": "dm", "user_id": "7", "session_partition": "a"}}
    config = GatewayConfig(platforms={Platform.SLACK: PlatformConfig(
        enabled=True, token="t", extra={"cron_continuable_surface": "in_channel"})})
    loop = asyncio.new_event_loop()
    worker = threading.Thread(target=loop.run_forever)
    worker.start()
    try:
        with patch("gateway.config.load_gateway_config", return_value=config):
            assert scheduler_delivery._deliver_result(job, "the report", adapters={Platform.SLACK: Live()}, loop=loop) is None
    finally:
        loop.call_soon_threadsafe(loop.stop)
        worker.join(5)
        loop.close()
    rows = raw_holder(db)._read_all("SELECT id, session_key FROM sessions")
    assert {session_key_partition(row["session_key"]) for row in rows
            if "the report" in json.dumps(transcript_rows(db, row["id"]))} == reached


# ── what a session started comes back to it ─────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("partition", [None, "a"])
async def test_a_loop_wakes_the_partition_it_was_set_in(tmp_path, monkeypatch, partition):
    from hermes_cli import loops
    from hermes_cli.goals import manager as goals

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(goals, "_DB_CACHE", {})
    runner = _make_runner()
    assert "Loop set" in await runner._handle_loop_command(
        MessageEvent(text="/loop 5m check the build", source=_source(partition)))
    runner.session_store = MagicMock(_entries={})  # after a restart: only the stored route names the chat
    runner._get_cached_session_source = lambda _key: None
    runner._session_key_for_source = build_session_key
    source, key = runner._loop_route_source(loops.load_loop("sid-gateway-loop").route, None)
    assert key == build_session_key(_source(partition)) and source.session_partition == partition


@pytest.mark.asyncio
@pytest.mark.parametrize("partition", [None, "a"])
async def test_a_job_a_command_makes_names_the_partition_it_was_made_in(partition):
    from cron.jobs import list_jobs
    from gateway.run import GatewayRunner

    await object.__new__(GatewayRunner)._handle_blueprint_command(
        MessageEvent(text="/blueprint morning-brief time=07:30", source=_source(partition)))
    (job,) = list_jobs()
    assert job["origin"]["chat_id"] == CHAT
    assert job["origin"].get("session_partition") == partition
    assert ("session_partition" in job["origin"]) is (partition is not None)


@pytest.mark.parametrize("partition", [None, "a"])
def test_a_completion_returns_to_the_partition_that_started_it(partition):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.session_store = MagicMock(_entries={})
    key = build_session_key(_source(partition))
    event = {"type": "async_delegation", "session_key": key}
    runner._enrich_async_delegation_routing(event)
    source = runner._build_process_event_source(event)
    assert build_session_key(source) == key and source.session_partition == partition


# ── input the adapter still holds ───────────────────────────────────────────


def test_a_reset_in_a_partition_drops_the_photo_burst_its_chat_still_holds():
    from plugins.platforms.telegram.adapter import TelegramAdapter

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="t"))
    held = MessageEvent(text="", source=_source())  # not asked about yet: the hook runs after the burst
    other = MessageEvent(text="", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="43", chat_type="dm", user_id="7"))
    adapter._pending_photo_batches = {"held": held, "other": other}
    adapter._discard_text_debounce(HOME_KEY + ":~partition=b")
    assert list(adapter._pending_photo_batches) == ["other"]


def test_the_helper_plugins_read_names_the_running_turns_partition():
    from hermes_cli.plugin_session import session_partition

    for partition in (None, "a"):
        tokens = set_session_vars(platform="telegram", chat_id=CHAT, session_key=build_session_key(_source(partition)))
        try:
            assert session_partition() == partition
        finally:
            clear_session_vars(tokens)
    assert session_partition() is None and session_key_partition(None) is None
