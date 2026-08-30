"""Desktop/TUI sessions adopt compression.summary_instructions on the next turn.

Desktop/TUI keeps the live compressor across turns, so an edit to
``compression.summary_instructions`` must land on it in place, and removing
the key must restore the empty default.
"""

from types import SimpleNamespace

from agent.compaction.context_compressor import ContextCompressor
from tui_gateway import server


def _session_with_compressor(**compression_ctor):
    compressor = ContextCompressor(
        model="gpt-5.6-sol",
        threshold_percent=0.85,
        config_context_length=272_000,
        quiet_mode=True,
        **compression_ctor,
    )
    agent = SimpleNamespace(
        model="gpt-5.6-sol",
        provider="openai-codex",
        context_compressor=compressor,
        compression_enabled=True,
        compression_idle_compact_after_seconds=0,
        codex_responses_native_compaction=False,
        codex_responses_compact_threshold=200_000,
    )
    return {"agent": agent, "session_key": "session-95151"}, compressor


def _sync_with_cfg(monkeypatch, session, cfg):
    monkeypatch.setattr(server, "_load_cfg", lambda: cfg)
    server._sync_agent_compression_with_config("sid-95151", session)


def test_live_summary_instructions_applies_on_next_turn_without_rebuild(monkeypatch):
    session, compressor = _session_with_compressor()
    custom = "Preserve ticket IDs. Omit {prices}."
    assert compressor.summary_instructions == ""

    _sync_with_cfg(monkeypatch, session, {"compression": {"summary_instructions": custom}})

    assert compressor.summary_instructions == custom


def test_removing_summary_instructions_restores_empty_default(monkeypatch):
    session, compressor = _session_with_compressor(
        summary_instructions="Preserve ticket IDs."
    )
    _sync_with_cfg(monkeypatch, session, {"compression": {}})
    assert compressor.summary_instructions == ""
