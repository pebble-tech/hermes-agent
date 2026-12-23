"""``resolve_session_partition``: which of a chat's conversations a message belongs to.

A chat holds one conversation, keyed by the chat. A plugin can keep several in one chat: its
``resolve_session_partition`` callback names an opaque partition for each inbound message, and the
partition becomes part of the session key (``SessionSource.session_partition``). The message is asked
about once, at the adapter door, before anything derives a key from it, so the running slot, the queue,
``/stop``, the agent cache, the transcript and recovery all follow from the key.

A callback's failure is not an answer: a raise, a timeout, an invalid token or two callbacks naming
different partitions put the message in ``ERROR_PARTITION``, never in the unpartitioned conversation.
Only a ``None`` from every callback, or no callback at all, means unpartitioned.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from gateway.profile_routing import ProfileRouteRejected
from hermes_cli.lifecycle import ask_hook, hook_known_unused
from session_keys import ERROR_PARTITION, is_partition_token, split_session_partition

logger = logging.getLogger(__name__)

PARTITION_HOOK = "resolve_session_partition"
# The budget of one message's whole question: its profile's scope, the ledger, plugins still loading and
# their answers. The door waits here, and on some adapters the receive loop behind it.
RESOLVE_TIMEOUT_SECONDS = 5.0


class PartitionDoorMixin:
    """The adapter's side: its door settles a message's partition before it derives a session key."""

    # ``settle_session_partition`` bound to the runner (``_wire_adapter_handlers``); None before that.
    _session_partition_fn: Optional[Callable[[Any], Awaitable[None]]] = None

    async def _settle_session_partition(self, event: Any) -> None:
        if self._session_partition_fn is not None:
            await self._session_partition_fn(event)

    @staticmethod
    def _key_before_door(session_key: str) -> str:
        """The key a message of *session_key*'s chat has while the adapter still buffers it: no plugin
        was asked yet, so it carries no partition."""
        return split_session_partition(session_key)[0]


async def settle_session_partition(runner: Any, event: Any) -> None:
    """Pin *event*'s partition on its own copy of its source (an adapter may reuse the object).

    Left alone: an internal event, one already routed to a session, and one whose partition is decided.
    With no plugin on the hook this neither awaits nor touches the event."""
    source = event.source
    if (source is None or event.internal or source.session_partition is not None
            or source.session_partition_settled or (event.metadata or {}).get("gateway_session_key")):
        return
    try:
        home = runner._profile_scope_key_for_source(source)  # plugins are per profile: ask the routed one's
    except ProfileRouteRejected:
        return  # a profile this gateway does not serve: admission refuses the message, in its own way
    # One question at a time per chat, so a slow answer cannot let a later message overtake this one,
    # not even one that arrives after the plugin is gone.
    lanes = runner.__dict__.setdefault("_partition_lanes", {})
    lane = (str(home), source.platform.value, source.chat_id)
    if lane not in lanes and hook_known_unused(PARTITION_HOOK, home=home):
        return
    from gateway.session_authority import keyed_turn
    async with keyed_turn(lanes, lane):
        partition = await _resolve(runner, event, source)
    event.source = _settled(source, partition)


async def _resolve(runner: Any, event: Any, source: Any) -> Optional[str]:
    now = asyncio.get_running_loop().time
    deadline = now() + RESOLVE_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout_at(deadline) as before_asking, runner._async_profile_scope_for_source(source):
            committed, partition = await asyncio.to_thread(_committed_partition, runner, event)
            if committed:
                return partition
            before_asking.reschedule(None)  # ask_hook keeps the rest of the budget, and names a late plugin
            answers = await ask_hook(PARTITION_HOOK, timeout=max(0.0, deadline - now()), event=event)
    except Exception:
        logger.warning("%s gave no answer for a %s message; it goes to the error partition",
                       PARTITION_HOOK, source.platform.value, exc_info=True)
        return ERROR_PARTITION
    named = [answer for answer in answers if answer is not None]
    if all(map(is_partition_token, named)) and len(set(named)) <= 1:
        return named[0] if named else None
    logger.warning("%s: a %s message goes to the error partition, the plugins %s", PARTITION_HOOK,
                   source.platform.value, "returned an invalid token" if not all(map(is_partition_token, named))
                   else "named different partitions")
    return ERROR_PARTITION


def _committed_partition(runner: Any, event: Any) -> tuple[bool, Optional[str]]:
    from gateway.session_authorities import active_authority
    authority = active_authority(runner)
    return (False, None) if authority is None else admitted_partition(authority, event)


def ledger_request_id(message_id: Any, edit_revision: Optional[str]) -> Optional[str]:
    """The id a chat message has in the admission ledger, None for one its platform gave no id. An edit is
    its own input, not a changed replay of the send."""
    if not message_id:
        return None
    return f"{message_id}:edit:{edit_revision}" if edit_revision else str(message_id)


def admitted_partition(authority: Any, event: Any) -> tuple[bool, Optional[str]]:
    """``(True, partition)`` of the conversation the ledger first admitted this message in, else ``(False,
    None)``: a redelivery is the same message, whatever a plugin would say now."""
    from gateway.platforms.webhook_ingress import native_principal
    from gateway.session_persistence import authority_persistence
    request_id = ledger_request_id(event.message_id, event.edit_revision)
    if request_id is None:
        return False, None
    rows = authority_persistence(authority).admissions.match(  # in admission order
        principal_id=native_principal(event.source), request_id=request_id)
    return next(((True, row.payload["native_text_v1"]["source"].get("session_partition"))
                 for row in rows if "native_text_v1" in row.payload), (False, None))


async def pin_admitted_partition(authority: Any, event: Any) -> None:
    """Send a redelivery to the conversation that already holds it, over whatever the door decided: the
    plugin may be gone, or the door's own ledger read may have timed out. Anything else keeps its very
    source object, which ``/retry`` binds its rewrite to."""
    if (not getattr(event, "message_id", None) or event.source is None or event.internal
            or (event.metadata or {}).get("gateway_session_key")):
        return
    source = event.source
    found, partition = await asyncio.to_thread(admitted_partition, authority, event)
    if found and partition != source.session_partition:
        event.source = _settled(source, partition)


def _settled(source: Any, partition: Optional[str]) -> Any:
    settled = copy.copy(source)
    settled.session_partition, settled.session_partition_settled = partition, True
    return settled
