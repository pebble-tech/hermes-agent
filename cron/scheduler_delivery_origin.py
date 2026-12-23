"""What a cron fire's delivery carries from its persisted job origin: the relay egress discriminators
and the conversation of the chat that records it."""

from __future__ import annotations

from typing import Any, Optional

# Transient ``job`` key: ``cron.scheduler_prompt.run_mirror`` of this run's pre-run script.
RUN_MIRROR_FLAG = "_run_mirror"


def run_detached(job: dict) -> bool:
    """Whether this run's script asked for its delivery to be recorded in no session."""
    return (job.get(RUN_MIRROR_FLAG) or {}).get("attach_to_session") is False


def mirror_partition(job: dict, origin: Optional[dict]) -> Optional[str]:
    """The partition of the target chat whose session records the delivery: the one this run's script
    named, else the one the job was created in when the target is that chat (*origin*, else None)."""
    said = job.get(RUN_MIRROR_FLAG) or {}
    return said["session_partition"] if "session_partition" in said else (origin or {}).get("session_partition")


def stamp_origin_discriminators(t: Any, route_metadata: dict, media_metadata: dict) -> None:
    """Stamp the origin's ``scope_id`` / ``user_id`` onto a live send's metadata.

    Relay egress is fail-closed on a discriminator and the RelayAdapter's caches are cold after every
    boot, so the persisted origin supplies them. Origin targets only (a fan-out target's recipient is not
    the origin's author); ``setdefault`` never overrides router or home stamping; ``user_id`` is read by
    relay transports only.
    """
    discriminators = (
        ("scope_id", t.origin.get("scope_id") if t.origin_target else None),
        ("user_id", t.origin_user_id if t.is_relay else None),
    )
    for key, value in discriminators:
        if value:
            route_metadata.setdefault(key, str(value))
            media_metadata.setdefault(key, str(value))
