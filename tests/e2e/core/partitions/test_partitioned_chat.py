"""One chat, several conversations: the real gateway with a plugin on ``resolve_session_partition``.

Every scenario runs ``python -m gateway.run`` with the chaos fake platform and the scripted fake
provider, sends into ONE direct chat, and reads the request bodies the model received. A message says
where it belongs with its first word: ``@a`` / ``@b`` switch the chat to that partition, ``@-`` back to
the unpartitioned conversation, ``@!`` makes the plugin raise; anything else stays where the chat is.
Each question carries a canary, so a body that holds another conversation's canary is a leak wherever it
came from.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

from tests.e2e.core.chaos._gateway_harness import GatewayProc
from tests.e2e.core.chaos._helpers import new_tag
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.waiting import wait_until

pytestmark = [pytest.mark.skipif(sys.platform != "linux", reason="the gateway harness is POSIX-only")]

PLUGIN = '''
import re
from pathlib import Path

from hermes_cli.plugin_session import session_partition

ACTIVE = Path(__file__).with_name("active")


async def resolve(event, **_):
    word = re.match(r"@([ab!-])", event.text or "")
    if word and word[1] == "!":
        raise RuntimeError("the partition store is down")
    if word:
        ACTIVE.write_text(word[1])
    active = ACTIVE.read_text() if ACTIVE.exists() else "-"
    return None if active == "-" else active


def register(ctx):
    ctx.register_hook("resolve_session_partition", resolve)
    ctx.register_hook("pre_llm_call", lambda **_: {"context": f"[partition={session_partition()}]"})
'''
CONFIG = """display:
  busy_input_mode: {mode}
auxiliary:
  title_generation:
    enabled: false
model_catalog:
  enabled: false
"""
CANARY = re.compile(r"canary-\w+")
WAIT_S = 90


def _text(body: dict[str, Any], *, roles: tuple[str, ...] = ("user", "assistant", "tool")) -> str:
    return json.dumps([m for m in body["messages"] if m.get("role") in roles])


def _last_user(body: dict[str, Any]) -> str:
    return json.dumps(next(m["content"] for m in reversed(body["messages"]) if m.get("role") == "user"))


class Chat:
    """The one chat, its gateway and its model."""

    def __init__(self, root: Path, srv: FakeLLMServer, mode: str):
        self.srv = srv
        self.gw = GatewayProc(root, srv.base_url, new_tag(), extra_config=CONFIG.format(mode=mode))
        plugin = self.gw.hermes_home / "plugins" / "partition-test"
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text("name: partition-test\nversion: 0.0.1\ndescription: test\n")
        (plugin / "__init__.py").write_text(PLUGIN)
        config = self.gw.hermes_home / "config.yaml"
        config.write_text(config.read_text().replace("enabled: [", "enabled: [partition-test, ").replace(
            "compression:\n  enabled: false\n", "compression:\n  enabled: true\n  protect_last_n: 2\n"))

    def bodies(self, canary: str) -> list[dict[str, Any]]:
        """Model requests whose newest user message holds *canary*."""
        return [b for b in self.srv.main_requests() if canary in _last_user(b)]

    def reply(self, text: str, since: int = 0) -> None:
        sent = self.gw.wait_for(lambda e: e.ev == "send" and text in (e.data.get("text") or ""), WAIT_S, text, since)
        assert sent is not None, f"no {text!r}\n{self.gw.log_tail()}"

    def ask(self, text: str) -> dict[str, Any]:
        """Send *text* (it holds a canary), wait for its answer, return the request it was asked with."""
        since, canary = self.gw.mark(), CANARY.search(text)[0]
        self.gw.send_user(text)
        self.reply(f"answer to {canary}", since)
        return self.bodies(canary)[0]

    def idle(self) -> None:
        since = self.gw.mark()
        assert self.gw.wait_for(lambda e: e.ev == "hb" and not e.data.get("busy"), WAIT_S, "idle", since)

    def command(self, text: str) -> str:
        since = self.gw.mark()
        self.gw.send_user(text)
        sent = self.gw.wait_for(lambda e: e.ev == "send", WAIT_S, text, since)
        assert sent is not None, self.gw.log_tail()
        return sent.data["text"]

    def sessions(self) -> dict[str, str]:
        """``session key -> id`` of the chat's live rows."""
        with sqlite3.connect(self.gw.state_db) as db:
            return dict(db.execute("SELECT session_key, id FROM sessions WHERE session_key IS NOT NULL "
                                   "AND ended_at IS NULL ORDER BY started_at"))

    def transcript(self, session_id: str) -> str:
        with sqlite3.connect(self.gw.state_db) as db:
            return "\n".join(str(c) for (c,) in db.execute(
                "SELECT content FROM messages WHERE session_id = ? ORDER BY id", (session_id,)))

    def queued(self, canary: str) -> bool:
        with sqlite3.connect(self.gw.state_db) as db:
            return any(canary in str(row) for row in db.execute(
                "SELECT * FROM session_admissions WHERE status = 'queued'"))


def _wait_for(condition) -> None:
    wait_until(condition, timeout=WAIT_S, interval=0.05)


def answer(record: dict[str, Any]):
    """Answers every question with its canary; one holding ``slow`` first runs a tool long enough for
    the test to act while that turn is busy."""
    body = record["body"]
    last, canary = _last_user(body), CANARY.search(_last_user(body))
    if "slow" in last and body["messages"][-1].get("role") != "tool":
        release = re.search(r"slow=(\S+?)[\s\"\\]", last)[1]
        return ToolCall("terminal", {"command": f"until [ -e {release} ]; do sleep 0.1; done; echo released"})
    return Text(f"answer to {canary[0] if canary else 'nothing'}", chunk_chars=64)


@contextmanager
def chat(root: Path, mode: str = "queue", responder=answer) -> Iterator[Chat]:
    with FakeLLMServer(responder) as srv:
        it = Chat(root, srv, mode)
        it.gw.start()
        try:
            yield it
        finally:
            it.gw.stop()


def _canaries(body: dict[str, Any]) -> set[str]:
    return set(CANARY.findall(_text(body)))


def test_each_conversation_reads_back_only_its_own_history(tmp_path):
    with chat(tmp_path) as c:
        c.ask("canary-home1 before any switch")
        assert _canaries(c.ask("@a canary-a1")) == {"canary-a1"}
        assert _canaries(c.ask("@b canary-b1")) == {"canary-b1"}
        back = c.ask("@a canary-a2")
        assert _canaries(back) == {"canary-a1", "canary-a2"}
        assert "[partition=a]" in _last_user(back)  # plugin code reads the turn's own partition
        # A plugin that fails: its own conversation, never the unpartitioned one or the active one.
        assert _canaries(c.ask("@! canary-err")) == {"canary-err"}
        home = c.ask("@- canary-home2")
        assert _canaries(home) == {"canary-home1", "canary-home2"}
        assert "[partition=None]" in _last_user(home)

        assert set(c.sessions()) == {
            f"agent:main:chaosfake:dm:chaos-chat{end}"
            for end in ("", ":~partition=a", ":~partition=b", ":~partition=_error")}
        for key, session_id in c.sessions().items():
            own = {"a": "canary-a", "b": "canary-b", "_error": "canary-err"}.get(
                key.partition(":~partition=")[2], "canary-home")
            assert all(found.startswith(own) for found in CANARY.findall(c.transcript(session_id)))


@pytest.mark.parametrize("mode", ["queue", "interrupt", "steer"])
def test_a_message_for_another_conversation_leaves_the_busy_one_alone(tmp_path, mode):
    release = tmp_path / "release"
    with chat(tmp_path, mode) as c:
        c.gw.send_user(f"@a canary-a1 slow={release} ")
        _wait_for(lambda: c.bodies("canary-a1"))
        # b answers while a's turn runs: not queued behind it, not steered into it, no interrupt of it.
        assert _canaries(c.ask("@b canary-b1")) == {"canary-b1"}
        # /new and /stop in b act on b alone.
        c.command("/new")
        assert _canaries(c.ask("canary-b2")) == {"canary-b2"}
        since = c.gw.mark()
        release.touch()
        c.reply("answer to canary-a1", since)
        done = c.bodies("canary-a1")[-1]
        assert "released" in _text(done, roles=("tool",)) and _canaries(done) == {"canary-a1"}
        assert _canaries(c.ask("@a canary-a2")) == {"canary-a1", "canary-a2"}


def test_a_background_process_reports_to_the_conversation_that_started_it(tmp_path):
    release = tmp_path / "release"

    def start_then_answer(record):
        body = record["body"]
        if "start" in _last_user(body) and body["messages"][-1].get("role") != "tool":
            return ToolCall("terminal", {"command": f"until [ -e {release} ]; do sleep 0.1; done; echo canary-aproc",
                                         "background": True, "notify_on_complete": True})
        return answer(record)

    with chat(tmp_path, responder=start_then_answer) as c:
        c.ask("@a canary-a1 start")
        c.ask("@b canary-b1")  # the chat has moved on when the process ends
        release.touch()
        _wait_for(lambda: c.bodies("canary-aproc"))
        wake = c.bodies("canary-aproc")[0]
        assert {"canary-a1", "canary-aproc"} <= _canaries(wake) and "canary-b1" not in _canaries(wake)
        assert "canary-aproc" not in _canaries(c.ask("canary-b2"))


def test_stop_ends_its_own_conversations_run_and_without_one_the_chats_other(tmp_path):
    hold_a, hold_b, hold_a2 = (tmp_path / name for name in ("hold-a", "hold-b", "hold-a2"))
    with chat(tmp_path) as c:
        c.gw.send_user(f"@a canary-a1 slow={hold_a} ")
        _wait_for(lambda: c.bodies("canary-a1"))
        c.gw.send_user(f"@b canary-b1 slow={hold_b} ")
        _wait_for(lambda: c.bodies("canary-b1"))
        c.command("/stop")
        since = c.gw.mark()
        hold_a.touch()
        c.reply("answer to canary-a1", since)  # a ran on
        assert len(c.bodies("canary-b1")) == 1

        c.gw.send_user(f"@a canary-a2 slow={hold_a2} ")
        _wait_for(lambda: c.bodies("canary-a2"))
        c.ask("@b canary-b2")
        c.command("/stop")  # b runs nothing now: the chat's only run is meant, whichever conversation has it
        assert _canaries(c.ask("@a canary-a3")) >= {"canary-a1", "canary-a3"}  # a is free again
        assert len(c.bodies("canary-a2")) == 1


def test_a_compressed_conversation_goes_on_in_its_own_partition(tmp_path):
    with chat(tmp_path) as c:
        c.ask("canary-home1")
        for n in range(1, 7):
            c.ask(f"@b canary-b{n} " + " ".join(f"detail-{n}-{i}" for i in range(600)))  # a summary must shrink it
        before = c.sessions()
        c.idle()
        since = c.gw.mark()
        c.gw.send_user("/compress")
        _wait_for(c.srv.aux_requests)
        c.idle()
        after = c.ask("canary-b7")
        assert "Fake summary" in _text(after) and "canary-home1" not in _text(after), c.gw.sends_since(since)
        head = c.sessions()
        assert head.keys() == before.keys()
        b = "agent:main:chaosfake:dm:chaos-chat:~partition=b"
        c.ask("@- canary-home2")
        for session_id in {before[b], head[b]}:  # neither the compressed session nor its continuation
            c.command(f"/resume {session_id}")
            assert _canaries(c.ask(f"canary-homeafter{session_id[-4:]}")).isdisjoint({"canary-b1", "canary-b7"})


def test_a_queued_message_replays_in_its_own_conversation_after_a_kill(tmp_path):
    never = tmp_path / "never"
    with chat(tmp_path) as c:
        c.ask("@b canary-b1")
        c.ask("@a canary-a1")
        c.gw.send_user(f"@b canary-b2 slow={never} ")
        _wait_for(lambda: c.bodies("canary-b2"))
        c.gw.send_user("@b canary-b3 queued")
        _wait_for(lambda: c.queued("canary-b3"))
        c.gw.send_user("@a canary-a2")  # the chat has moved on when the gateway dies
        c.reply("answer to canary-a2")
        assert c.gw.proc is not None
        c.gw.proc.kill()
        c.gw.stop()

        c.gw.exit_code, c.gw.events = None, []
        never.touch()
        c.gw.start()
        c.reply("answer to canary-b3")
        replayed = _canaries(c.bodies("canary-b3")[-1])
        assert "canary-b1" in replayed and not {f for f in replayed if not f.startswith("canary-b")}
        assert _canaries(c.ask("@a canary-a3")) == {"canary-a1", "canary-a2", "canary-a3"}
