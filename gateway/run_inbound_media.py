"""Inbound attachment re-homing for multiplexed gateways, the ``transform_inbound_media`` plugin hook,
and the durable form of an image turn (moved out of ``gateway/run_inbound.py``)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

from gateway.platforms.event import MessageEvent
from hermes_constants import get_hermes_dir, get_hermes_home, get_routing_process_hermes_home, hermes_home_key
from terminal_backends.credential_files import to_agent_visible_cache_path

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")


_OBSERVED_DIRS = {"document": "documents", "image": "images", "audio": "audio", "video": "videos"}


def observed_media_text(content: str, metadata: dict | None) -> str:
    """Render the observation in this turn, without changing the saved transcript or its caption."""
    media = (metadata or {}).get("observed_media")
    if isinstance(media, dict) and isinstance(media.get("length"), int):
        kind = media.get("kind")
        prefix = content[:-media["length"]] + f"[{kind} '{media.get('name')}'"
    else:
        # Older rows have only the generated final line. Never resolve a path from chat text.
        prefix, _, location = content.rpartition(" saved at: ")
        if "] (not attached inline; to look at it use " not in location:
            return content
        kind = prefix.rpartition("\n")[2].partition(" '")[0].removeprefix("[")
    if not isinstance(kind, str) or kind not in _OBSERVED_DIRS:
        return content
    root = get_hermes_dir(f"cache/{_OBSERVED_DIRS[kind]}", f"{kind}_cache")
    return content if to_agent_visible_cache_path(str(root)) else f"{prefix} unavailable in this sandbox]"


def audio_marker(transcript: str | None, visible: str | None) -> str:
    if transcript is not None:
        return f'"{transcript}"\n[User sent audio: {visible or "unavailable in this sandbox"}]'
    location = f'available at: {visible}' if visible else 'unavailable in this sandbox'
    return f'[voice message could not be transcribed automatically; the audio is {location}]'


def unavailable_attachment(text: str, raw: str) -> str:
    # Native admission retains the basename but replaces the adapter URL with a digest path.
    # Match only a generated reply suffix; never look up a path taken from the caption.
    path = Path(raw)
    if path.parent.parent.name == 'native-inputs':
        text = re.sub(r"(\[Replied-to \w+ '[^\n]*?') saved at: [^\n\]]*[/\\]" + re.escape(path.name) + r'\]',
                      r'\1 unavailable in this sandbox]', text)
    return text.replace(f'saved at: {raw}]', 'unavailable in this sandbox]').replace(raw, 'unavailable in this sandbox')


def _render_attachment(event: MessageEvent, raw: str, dest: str | None) -> None:
    # Queued voice turns consume the prepared transcript instead of event.text.
    pending = getattr(event, "_gateway_pending_stt_text", None)
    if dest and not pending and not event.text:
        return
    visible = to_agent_visible_cache_path(dest, host_spill=True) if dest else None

    def render(text: str) -> str:
        if not dest and raw not in text:
            return f"[File unavailable in this sandbox]\n{text}"
        if not visible:
            return unavailable_attachment(text, raw)
        return text.replace(raw, visible) if dest != raw else text

    event.text = render(event.text or '')
    if pending:
        # A cached note was rendered under the launch profile, whose SSH/Docker alias
        # cannot be recovered by translating its host path under the receiving profile.
        clips = getattr(event, '_gateway_pending_stt_clips', {})
        if raw in clips:
            transcript, note = clips[raw]
            updated = audio_marker(transcript, visible) if transcript is not None or 'the audio is ' in note else note
            pending = pending.replace(note, updated, 1)
            clips[dest or raw] = (transcript, updated)
            if dest and dest != raw:
                del clips[raw]
        pending = render(pending)
        event.__dict__["_gateway_pending_stt_text"] = pending


def _destination(src: Path, launch: Path, active: Path) -> Path | None:
    for kind, subdir in _OBSERVED_DIRS.items():
        modern, legacy = f'cache/{subdir}', f'{kind}_cache'
        for root in (launch / modern, launch / legacy):
            if src.is_relative_to(root):
                return get_hermes_dir(modern, legacy, home=active) / src.relative_to(root)
    if src.is_relative_to(launch / 'cache'):
        return active / src.relative_to(launch)
    return None


def rehome_inbound_media(event: MessageEvent) -> None:
    """Move adapter-cached attachments into the ACTIVE profile's ``cache/`` and repoint the event.

    Adapters download and cache an attachment BEFORE the gateway routes the event to a profile, so
    on a multiplexed gateway the file lands under the launch home while the routed turn's sandbox
    mounts (``get_cache_directory_mounts``) and vision's ``_media_cache_roots`` resolve the routed
    profile's ``cache/`` — the agent is handed a mounted, empty directory (#101134). Runs inside the
    routed scope at the shared preprocessing choke point (every adapter, every media kind).
    Even when no move is needed, the receiving terminal decides which notes may name the file.
    """
    if not event.media_urls:
        return
    active, launch = Path(get_hermes_home()), Path(get_routing_process_hermes_home())
    same = hermes_home_key(active) == hermes_home_key(launch)
    failed = []
    rewritten = list(event.media_urls)
    for i, raw in enumerate(event.media_urls):
        if not raw:
            continue
        src = Path(raw)
        dest = None if same else _destination(src, launch, active)
        if not dest:
            _render_attachment(event, raw, raw)
            continue
        try:
            if not src.is_file():
                raise FileNotFoundError(raw)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
        except OSError:
            logger.warning("Could not move inbound attachment %s into the routed profile's cache", raw, exc_info=True)
            # Host consumers still need the bytes; only the annotation depends on terminal access.
            if src.is_file():
                _render_attachment(event, raw, raw)
                continue
            _render_attachment(event, raw, None)
            failed.append(i)
            continue
        rewritten[i] = str(dest)
        if raw in event.media_origin:
            event.media_origin[str(dest)] = event.media_origin.pop(raw)
        _render_attachment(event, raw, str(dest))
    event.media_urls = rewritten
    # Keep the parallel arrays aligned when a source cannot be used.
    if failed:
        for field in ('media_urls', 'media_types', 'media_text_inlined', 'media_filenames'):
            setattr(event, field, [item for i, item in enumerate(getattr(event, field)) if i not in failed])


TRANSFORM_INBOUND_MEDIA_HOOK = "transform_inbound_media"
# Lower bound of the ceiling on the whole hook call. Transcoding a video takes minutes, far past the
# per-callback ``plugins.hook_callback_timeout`` default, so that setting only ever raises it.
_TRANSFORM_CEILING_FLOOR_SECS = 300.0
# ``(new_subpath, legacy_name)`` of the gateway media caches (``gateway/platforms/base.py`` getters):
# the only places a replacement attachment may live. Not all of ``cache/``: it also holds tool spillover
# and pruned tool results, which must never reach vision, STT or the agent as "the user's file".
_DOCUMENT_CACHE_DIR = ("cache/documents", "document_cache")
_MEDIA_CACHE_DIRS = (("cache/images", "image_cache"), ("cache/audio", "audio_cache"),
                     ("cache/videos", "video_cache"), _DOCUMENT_CACHE_DIR,
                     ("cache/screenshots", "browser_screenshots"))
_NO_TRANSFORM: tuple[Optional[str], frozenset[str]] = (None, frozenset())


def _transform_ceiling() -> Optional[float]:
    from hermes_cli.plugins import _resolve_hook_callback_timeout
    timeout = _resolve_hook_callback_timeout()
    return max(_TRANSFORM_CEILING_FLOOR_SECS, timeout) if timeout > 0 else None


def _media_cache_roots() -> tuple[list[Path], Path]:
    """``(roots, retained)``: the media cache dirs in use, selected as the getters select them
    (``get_hermes_dir``: a populated legacy dir wins), and the native-inputs store of admitted
    originals inside the document one (``native_inputs_store``). Resolved, never created: the
    layout not in use is not a root, so a retained store left under it is outside every root.
    Each layout is read once: the store comes from the document root already selected, so a
    legacy dir populated mid-call cannot give the allowlist and the deny different layouts."""
    from hermes_constants import get_hermes_dir
    selected = {pair: get_hermes_dir(*pair) for pair in _MEDIA_CACHE_DIRS}
    return ([root.resolve() for root in selected.values()],
            (selected[_DOCUMENT_CACHE_DIR] / "native-inputs").resolve())


def _accept_new_media_file(raw: str, roots: list[Path], retained: Path) -> Optional[str]:
    """Resolved path of a file a plugin made, when the gateway may hand it on: a regular file with one
    link, no larger than the inbound media cap, inside a media cache in use and outside the native-inputs
    store (admitted originals); else ``None``. Not following a symlink also refuses one pointing inside."""
    from agent.file_safety import deny_path_under
    from gateway.platforms.base import get_inbound_media_max_bytes
    path = Path(raw)
    if not path.is_absolute() or stat.S_ISLNK(path.lstat().st_mode):
        return None
    real = path.resolve(strict=True)
    if not any(real.is_relative_to(root) for root in roots) or deny_path_under(real, retained):
        return None
    info = os.stat(real, follow_symlinks=False)
    limit = get_inbound_media_max_bytes()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (limit > 0 and info.st_size > limit):
        return None
    return str(real)


def _validated_attachments(result: Any, inputs: list[dict[str, Any]]) -> Optional[tuple]:
    """``(attachments, note)`` from one callback's return, or ``None`` when any part is invalid (the
    whole return is refused). An attachment naming an input's path passes through with that input's
    path, name and inlined flag; any other path must pass :func:`_accept_new_media_file`, all against
    one selection of the cache roots."""
    if not isinstance(result, dict) or not isinstance(result.get("attachments"), list):
        return None
    note = result.get("note")
    if note is not None and not isinstance(note, str):
        return None
    by_real = {os.path.realpath(item["path"]): item for item in inputs}
    accepted, layout = [], None
    for item in result["attachments"]:
        if not isinstance(item, dict):
            return None
        path, mime, name = item.get("path"), item.get("mime_type"), item.get("original_name", "")
        if not (isinstance(path, str) and path and isinstance(mime, str) and mime.strip()
                and isinstance(name, str)):
            return None
        source = by_real.get(os.path.realpath(path))
        if source is not None:
            accepted.append({**source, "mime_type": mime.strip(), "new": False})
            continue
        try:
            layout = layout or _media_cache_roots()
            real = _accept_new_media_file(path, *layout)
        except (OSError, ValueError, RuntimeError):
            real = None
        if real is None:
            logger.debug("%s: refused %r (not a regular file in a gateway media cache)",
                         TRANSFORM_INBOUND_MEDIA_HOOK, path)
            return None
        accepted.append({"path": real, "mime_type": mime.strip(), "original_name": name,
                         "text_inlined": None, "new": True})
    return accepted, (note.strip() or None) if note else None


async def transform_inbound_media(event: MessageEvent, source: Any, session_key: str) -> tuple:
    """Fire ``transform_inbound_media`` and apply the first valid replacement to *event*'s media.

    Returns ``(note, new_paths)``: the plugin's note for the agent (spliced in as literal text, never
    expanded as ``@`` references) and the files the plugin made, so derived audio reaches STT whatever
    the message type. Fail-open: no callback, a refused, raising or slow return leaves the media as
    they were. The payload is a plain snapshot; the four parallel media lists are replaced together."""
    if not event.media_urls:
        return _NO_TRANSFORM
    from hermes_cli.lifecycle import ainvoke_hook, has_hook
    if not has_hook(TRANSFORM_INBOUND_MEDIA_HOOK):
        return _NO_TRANSFORM
    types, names = event.media_types or [], getattr(event, "media_filenames", None) or []
    inlined = getattr(event, "media_text_inlined", None) or []
    inputs = [{"path": p, "mime_type": types[i] if i < len(types) else "",
               "original_name": names[i] if i < len(names) else "",
               "text_inlined": inlined[i] if i < len(inlined) else None} for i, p in enumerate(event.media_urls)]
    try:
        results = await asyncio.wait_for(ainvoke_hook(
            TRANSFORM_INBOUND_MEDIA_HOOK,
            attachments=[{k: item[k] for k in ("path", "mime_type", "original_name")} for item in inputs],
            message_type=getattr(event.message_type, "value", ""),
            platform=source.platform.value if source.platform else "", session_key=session_key,
            # The turn's session message id (``HERMES_SESSION_MESSAGE_ID``, ``GatewayRunner._set_session_env``);
            # ``event.message_id`` can differ (a debounced merge advances it, voice joins clear the source's).
            message_id=str(source.message_id) if source.message_id else ""), _transform_ceiling())
        valid = [v for v in (_validated_attachments(r, inputs) for r in results) if v is not None]
    except asyncio.CancelledError:
        raise
    except Exception:  # TimeoutError included: the original media go ahead
        logger.warning("%s failed; keeping the original media", TRANSFORM_INBOUND_MEDIA_HOOK, exc_info=True)
        return _NO_TRANSFORM
    if len(valid) < len(results):
        logger.warning("%s: ignored %d invalid result(s): wrong shape, or a path that is not a regular "
                       "file in a gateway media cache", TRANSFORM_INBOUND_MEDIA_HOOK, len(results) - len(valid))
    if not valid:
        return _NO_TRANSFORM
    if len(valid) > 1:
        logger.warning("%s: skipped %d valid result(s) after the first in registration order won",
                       TRANSFORM_INBOUND_MEDIA_HOOK, len(valid) - 1)
    attachments, note = valid[0]
    event.media_urls = [a["path"] for a in attachments]
    event.media_types = [a["mime_type"] for a in attachments]
    event.media_filenames = [a["original_name"] for a in attachments]
    event.media_text_inlined = [a["text_inlined"] for a in attachments]
    return note, frozenset(a["path"] for a in attachments if a["new"])


def record_vision_note(event: Any, message_text: str, enriched: str, image_paths: list[str]) -> str:
    """``enriched``, remembering on *event* the exact text-mode vision note it put ahead of
    *message_text* (a description plus the host cache path, written for the model) so
    ``durable_user_text`` can swap it for image refs. Native routing adds no note."""
    noted = isinstance(enriched, str) and enriched != message_text and enriched.endswith(message_text)
    event._gateway_vision_note = (
        (enriched[:len(enriched) - len(message_text)], list(image_paths)) if noted else None)
    return enriched


def durable_user_text(event: Any, message_text: Any) -> Any:
    """Authored text for the durable user row: the Discord note peeled off
    (``strip_discord_triggering_note``) and this event's vision note swapped for
    ``@image:<path>`` refs, the form Desktop and Mobile render as a thumbnail under the typed
    text. Both notes keep riding ``message_text`` and so the replay-only ``api_content`` sidecar."""
    from gateway.run_inbound import strip_discord_triggering_note
    text = strip_discord_triggering_note(event, message_text)
    vision = getattr(event, "_gateway_vision_note", None)
    if not vision or not isinstance(text, str) or vision[0] not in text:
        return text
    from agent.context_references import format_reference_value
    note, image_paths = vision
    authored = text.replace(note, "", 1).rstrip("\n")
    present = set(authored.splitlines())
    refs = "\n".join(dict.fromkeys(
        ref for ref in (f"@image:{format_reference_value(p)}" for p in image_paths if os.path.exists(p))
        if ref not in present))
    if not refs:
        return authored or text
    return f"{authored}\n{refs}" if authored else refs


def unprepared_user_text(event: Any) -> str:
    """The durable user text of an event whose turn ended before its text was prepared: what the sender
    typed (references as chips, as a finished turn stores them) plus a ref per attachment the text does
    not name, so a message that is only a photo is not stored as nothing."""
    from agent.context_references import format_reference_value, parse_context_references, render_reference_chips
    from gateway.run import _event_media_is_image
    text = durable_user_text(event, event.text) if isinstance(event.text, str) else ""
    text = render_reference_chips(text, parse_context_references(text))
    refs = [f"@{'image' if _event_media_is_image(event, i) else 'file'}:{format_reference_value(path)}"
            for i, path in enumerate(event.media_urls or []) if path and path not in text]
    return "\n".join(part for part in (text, *refs) if part)


async def clarify_reply(runner: Any, event: MessageEvent, source: Any, pending: Any) -> tuple[str, str, bool]:
    """``(typed, answer, has_file)`` for a reply to the question *pending*. *typed*, the sender's own words,
    decides whether it is a pick or a command and is what the answered card shows. *answer* is for the
    waiting tool: on a free-text answer, everything the message says plus a path note per file the sender
    sent. A file on the message they replied to is context, never their answer."""
    if not event.media_urls:
        text = await runner._prepare_clarify_reply_text(event)
        return text, text, False
    from approval.clarify_gateway import is_selection
    from gateway.run import _event_media_is_stt_input
    async with runner._async_profile_scope_for_source(source):  # the asking agent's sandbox, cache and STT
        rehome_inbound_media(event)
        own = [i for i, path in enumerate(event.media_urls) if event.media_origin.get(path) != "quoted"]
        speech = [i for i in own if _event_media_is_stt_input(event, i)]
        # A typed reply to a voice note is only its typed text (``_prepare_clarify_reply_text``).
        text = getattr(event, "_telegram_replied_voice_typed_text", None) or event.text or ""
        typed = (text if event.typed_text is None else event.typed_text).strip()
        if not own:
            typed = typed or text.strip()
        elif typed == runner._EMPTY_TEXT_PLACEHOLDER:
            typed = ""
        if speech:
            said, transcripts = await runner._transcribe_pending_audio_event_once(event)
            heard = "\n\n".join(t.strip() for t in transcripts if t.strip())
            if speech == own:  # voice alone answers with what was said; unheard, the question stays open
                return heard, heard, False
            text, typed = said or "", typed or heard
        takes_text = not pending.choices or pending.awaiting_text
        if not takes_text or is_selection(pending, typed, with_file=bool(own)):
            return typed, typed, bool(own)
        notes = "\n\n".join(_attachment_note(runner, event, i) for i in own if i not in speech)
        return typed, (runner._prepend_media_prefix(notes, text) if notes else text).strip(), bool(own)


def _attachment_note(runner: Any, event: MessageEvent, i: int) -> str:
    """The path note a normal turn gives attachment *i*. An image gets a path too, not a description:
    the agent is waiting."""
    one = replace(event, **{name: getattr(event, name)[i:i + 1] for name in (
        "media_urls", "media_types", "media_text_inlined", "media_filenames")})
    path, names = one.media_urls[0], runner._inbound_original_names(one)
    images, _stt, audio_files, videos = runner._classify_inbound_media(one, True)
    note = runner._prepend_inbound_media_file_notes("", audio_files, videos, names)
    note = runner._prepend_inbound_document_notes(one, note)
    if images:
        _display, visible = runner._inbound_attachment_display_name(path, names.get(path, ""))
        where = (f"It is saved at: {visible}. Look at it with vision_analyze (image_url: {visible}) when the "
                 "answer depends on it.") if visible else "File unavailable in this sandbox."
        note = f"[The user sent an image. {where}]"
    if event.media_origin.get(path) == "forwarded":
        note = note.replace("[The user sent ", "[The user forwarded ", 1)
    return note.strip()


def _build_document_context_note(
    display_name: str, agent_path: str | None, mtype: str, *, content_inlined: bool = True) -> str:
    """Context note prepended to a user turn when they attach a document.
    ``content_inlined=False`` = cached without content, so tell the agent to read it. Binary docs must
    say *extract* the text; "ask the user" made it punt."""
    if agent_path is None:
        inline = " Its content has been included below." if content_inlined else ""
        return f"[The user sent a document: '{display_name}'. File unavailable in this sandbox.{inline}]"
    if mtype.startswith("text/") and content_inlined:
        return (
            f"[The user sent a text document: '{display_name}'. Its content has been included below. "
            f"The file is also saved at: {agent_path}]")
    if mtype.startswith("text/"):
        return (
            f"[The user sent a text document: '{display_name}'. It is saved at: {agent_path}. "
            f"Its content is not inlined here. Read the cached file yourself before answering "
            f"when the user's request involves its contents.]")
    return (
        f"[The user sent a document: '{display_name}'. It is saved at: {agent_path}. "
        f"Its text is not inlined here (it's a binary format such as PDF or DOCX). "
        f"To read it, extract the document's text yourself — for example with the "
        f"terminal tool or the pdf skill's OCR support — before answering, instead "
        f"of asking the user to paste the contents.]")
