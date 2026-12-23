"""``SessionSource.session_partition`` in the source's JSON and in the session key.

Off is unchanged: the literals below are what the code before partitions wrote for the same sources."""

import pytest

from gateway.config import Platform
from gateway.session import SessionSource, build_session_key, parse_session_key
from gateway.session_detached import detached_key, detached_session_id
from session_keys import ERROR_PARTITION, session_key_partition
from session_rules import route_entries


def _source(platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", **extra):
    return SessionSource(platform=platform, chat_id=chat_id, chat_type=chat_type, user_id="7", **extra)


UNPARTITIONED = [
    (_source(), "agent:main:telegram:dm:42",
     {"platform": "telegram", "chat_type": "dm", "chat_id": "42"}),
    (_source(thread_id="9"), "agent:main:telegram:dm:42:9",
     {"platform": "telegram", "chat_type": "dm", "chat_id": "42", "thread_id": "9"}),
    (_source(chat_id="-100", chat_type="group"), "agent:main:telegram:group:-100:7",
     {"platform": "telegram", "chat_type": "group", "chat_id": "-100"}),
    (_source(chat_id="c", chat_type="channel"), "agent:main:telegram:channel:c:7",
     {"platform": "telegram", "chat_type": "channel", "chat_id": "c"}),
    (_source(Platform.DISCORD, "t1", "thread", thread_id="t1"), "agent:main:discord:thread:t1:t1",
     {"platform": "discord", "chat_type": "thread", "chat_id": "t1", "thread_id": "t1"}),
    (_source(Platform.SLACK, "C123", "group", scope_id="T123", thread_id="1700000000.000100"),
     "agent:main:slack:group:T123:C123:1700000000.000100",
     {"platform": "slack", "chat_type": "group", "chat_id": "C123", "scope_id": "T123",
      "thread_id": "1700000000.000100"}),
    (_source(chat_id="", chat_type="dm"), "agent:main:telegram:dm:7",
     {"platform": "telegram", "chat_type": "dm", "chat_id": "7"}),
]


@pytest.mark.parametrize("source, key, parsed", UNPARTITIONED, ids=[key for _, key, _ in UNPARTITIONED])
def test_without_a_partition_the_key_its_parse_and_the_json_are_the_historical_ones(source, key, parsed):
    assert build_session_key(source) == key
    assert parse_session_key(key) == parsed
    assert "session_partition" not in source.to_dict()


@pytest.mark.parametrize("source, key, parsed", UNPARTITIONED, ids=[key for _, key, _ in UNPARTITIONED])
def test_a_partition_ends_the_key_and_parses_back_beside_the_same_chat(source, key, parsed):
    partitioned = SessionSource.from_dict({**source.to_dict(), "session_partition": "project-b"})
    assert partitioned.to_dict()["session_partition"] == "project-b"
    assert build_session_key(partitioned) == f"{key}:~partition=project-b"
    assert parse_session_key(build_session_key(partitioned)) == {**parsed, "session_partition": "project-b"}


@pytest.mark.parametrize("invalid", ["", "a:b", "_error", "-x", "x" * 65, "a\n", 5, True])
def test_an_invalid_partition_is_the_error_partition_never_the_unpartitioned_conversation(invalid):
    built, assigned = _source(session_partition=invalid), _source()
    assigned.session_partition = invalid
    for source in (built, assigned):
        assert session_key_partition(build_session_key(source)) == ERROR_PARTITION
    assert SessionSource.from_dict(built.to_dict()).session_partition == ERROR_PARTITION


def test_chat_ids_that_look_partitioned_never_meet_a_partitioned_key():
    ids = ["42", "42:~partition=a", "42:~partition=a:~", "42:~partition=a:~partition=b", "42:~partition=_error"]
    keys = {}
    for chat_id in ids:
        for partition in (None, "a", "b", ERROR_PARTITION):
            key = build_session_key(_source(Platform.MATRIX, chat_id, session_partition=partition))
            assert keys.setdefault(key, (chat_id, partition)) == (chat_id, partition)
            assert session_key_partition(key) == partition


def test_the_stores_copy_of_the_source_and_key_rules_agree():
    source = _source(session_partition="project-b")
    copy = route_entries.SessionSource.from_dict(source.to_dict())
    assert copy.to_dict() == source.to_dict()
    assert route_entries.build_session_key(copy) == build_session_key(source)


def test_a_conversation_its_chat_moved_past_keeps_its_partition():
    key = detached_key("agent:main:telegram:dm:42:~partition=b", "sid-1")
    assert session_key_partition(key) == "b" and detached_session_id(key) == "sid-1"
    assert detached_key("agent:main:telegram:dm:42", "sid-1") == "agent:main:detached:sid-1"
