"""The profile and the partition a gateway session key names.

A gateway session key is ``agent:<ns>:...``; the ``<ns>`` slot is the profile namespace, ``main`` for the default profile and the marked ``main~`` for a profile literally named ``main``. A conversation of a partitioned chat (``SessionSource.session_partition``) ends its key in ``:~partition=<token>``; a key without that ending is the chat's unpartitioned conversation.
"""

from __future__ import annotations

import re
from typing import Any, Optional

__all__ = ["ERROR_PARTITION", "PARTITION_MARK", "effective_partition", "is_partition_token", "partition_suffix",
           "partitioned_session_key", "profile_from_session_key_namespace", "session_key_partition",
           "session_key_profile", "split_session_partition"]

PARTITION_MARK = ":~partition="
# Where a message goes whose partition could not be established. No plugin can name it: a token starts
# with a letter or a digit.
ERROR_PARTITION = "_error"
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_TOKEN_RE = re.compile(_TOKEN)
_PARTITIONED_RE = re.compile(rf"(.*){PARTITION_MARK}({_TOKEN}|{ERROR_PARTITION})", re.DOTALL)
# An unpartitioned key whose own ids end like a partition (chat ids are free text) carries one more
# ``:~`` than they do, so it never reads as, or equals, a partitioned key.
_ESCAPE = ":~"
_LOOKS_PARTITIONED_RE = re.compile(rf".*{PARTITION_MARK}(?:{_TOKEN}|{ERROR_PARTITION})(?:{_ESCAPE})*", re.DOTALL)


def is_partition_token(value: Any) -> bool:
    """Whether a plugin may name *value* as a partition: 1 to 64 of ``A-Z a-z 0-9 _ -``, the first a letter or digit."""
    return isinstance(value, str) and _TOKEN_RE.fullmatch(value) is not None


def effective_partition(value: Any) -> Optional[str]:
    """The partition *value* stands for: None only for None. Anything else that is not a token is
    ``ERROR_PARTITION``, never the unpartitioned conversation."""
    return value if value is None or is_partition_token(value) else ERROR_PARTITION


def partition_suffix(partition: str) -> str:
    """The end of every session key of *partition*."""
    return f"{PARTITION_MARK}{effective_partition(partition)}"


def partitioned_session_key(base: str, partition: Optional[str]) -> str:
    """The key of the *partition* conversation (None: the unpartitioned one) of the chat *base* names."""
    if partition is not None:
        return base + partition_suffix(partition)
    return base + _ESCAPE if _LOOKS_PARTITIONED_RE.fullmatch(base) else base


def split_session_partition(session_key: str) -> tuple[str, Optional[str]]:
    """Inverse of :func:`partitioned_session_key`: ``(base, partition)``."""
    if match := _PARTITIONED_RE.fullmatch(session_key):
        return match[1], match[2]
    if session_key.endswith(_ESCAPE) and _LOOKS_PARTITIONED_RE.fullmatch(session_key):
        return session_key.removesuffix(_ESCAPE), None
    return session_key, None


def session_key_partition(session_key: Any) -> Optional[str]:
    """The partition a session key names, None for an unpartitioned one and for a keyless row."""
    return split_session_partition(session_key)[1] if isinstance(session_key, str) else None


def profile_from_session_key_namespace(namespace: str) -> str:
    """Inverse of ``gateway.session._session_key_namespace`` for the ``<ns>`` slot of a key:
    ``"default"`` for ``main``, ``"main"`` for the marked ``main~``, else the slot is the profile id."""
    if namespace == "main":
        return "default"
    return "main" if namespace == "main~" else namespace


def session_key_profile(session_key: Any) -> Optional[str]:
    """Profile encoded in an ``agent:<ns>:…`` gateway key (``default`` for ``main``), or None for a
    keyless row (CLI/subagent lineage) or a key another producer minted (hosted rooms, tests)."""
    if not isinstance(session_key, str):
        return None
    parts = session_key.split(":")
    if len(parts) < 3 or parts[0] != "agent" or not parts[1]:
        return None
    return profile_from_session_key_namespace(parts[1])
