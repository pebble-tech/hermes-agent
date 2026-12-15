"""A cron job whose primary provider failed credential resolution and ran on a fallback entry must say
so in the delivered report (#74349): the cron agent has no status rail, so the pre-agent switch would
otherwise live only in the scheduler log. Drives the real ``run_job`` path with AIAgent and
``resolve_runtime_provider`` mocked."""
from unittest.mock import MagicMock, patch

from hermes_cli.auth import AuthError
from tests.cron.test_scheduler import _run_owned_job, close_storage_handles

_JOB = {"id": "fb-test", "name": "fb test", "prompt": "hello", "model": None, "provider": None,
        "provider_snapshot": None, "base_url": None}


def _run(tmp_path, *, response: str, primary_fails: bool):
    (tmp_path / "config.yaml").write_text(
        "model:\n  default: gpt-5.6-sol\n  provider: openai-codex\n"
        "fallback_providers:\n  - provider: anthropic\n    model: claude-sonnet-5\n    api_key: fb-key\n")

    fake_db = MagicMock()

    def _resolve(**kwargs):
        # An unpinned job resolves the primary with requested=None (persisted config); only the
        # fallback entry names its provider explicitly.
        if primary_fails and kwargs.get("requested") != "anthropic":
            raise AuthError("expired")
        return {"api_key": "k", "base_url": "https://example.invalid/v1",
                "provider": kwargs.get("requested") or "openai-codex", "api_mode": "chat_completions"}

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", return_value=fake_db), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=_resolve), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.return_value = {"final_response": response}
        # Cron turns execute inside the gateway owner: drive the production owner bridge.
        success, _output, final, error = _run_owned_job(dict(_JOB), tmp_path, fake_db)
    return success, final, error, agent_cls.call_args.kwargs


def test_fallback_run_prepends_the_switch_notice_to_the_delivered_report(tmp_path):
    success, final, error, agent_kwargs = _run(tmp_path, response="Morning brief: all green.", primary_fails=True)
    assert (success, error) == (True, None)
    assert agent_kwargs["provider"] == "anthropic" and agent_kwargs["model"] == "claude-sonnet-5"
    assert "_fallback_notice" not in agent_kwargs
    first, _, rest = final.partition("\n\n")
    assert "openai-codex/gpt-5.6-sol" in first and "anthropic/claude-sonnet-5" in first
    assert rest == "Morning brief: all green."


def test_primary_run_and_silent_fallback_run_are_untouched(tmp_path):
    _s, final, _e, _k = _run(tmp_path, response="Morning brief: all green.", primary_fails=False)
    assert final == "Morning brief: all green."
    # [SILENT] keeps its whole-response contract so the delivery stays suppressed.
    _s, final, _e, _k = _run(tmp_path, response="[SILENT]", primary_fails=True)
    assert final == "[SILENT]"


def _run_real_agent(tmp_path, monkeypatch, *, response: str, primary_fails: bool, hook=None):
    """``_run`` with a real AIAgent turn (fake completion), so ``transform_llm_output`` fires where it
    does in production. ``hook`` maps the hook's ``response_text`` to its return value."""
    import run_agent
    from types import SimpleNamespace

    seen = []

    def invoke_hook(hook_name, **kwargs):
        if hook_name != "transform_llm_output":
            return []
        seen.append(kwargs["response_text"])
        return [hook(kwargs["response_text"])] if hook else []

    def completion(**_kwargs):
        msg = SimpleNamespace(content=response, tool_calls=None, reasoning=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                               model="fake/model")

    real_cls = run_agent.AIAgent

    def build(*args, **kwargs):
        with patch("tools.schemas.get_tool_definitions", return_value=[]), \
             patch("tools.schemas.check_toolset_requirements", return_value={}), \
             patch("agent.process_bootstrap.OpenAI"):
            agent = real_cls(*args, **dict(kwargs, quiet_mode=True, skip_context_files=True, skip_memory=True))
        agent.client = MagicMock()
        agent.client.chat.completions.create = completion
        agent._persist_session = lambda *a, **k: None
        agent._flush_messages_to_session_db = lambda *a, **k: None
        agent._save_trajectory = lambda *a, **k: None
        return agent

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", invoke_hook)
    (tmp_path / "config.yaml").write_text(
        "model:\n  default: gpt-5.6-sol\n  provider: openai-codex\n"
        "fallback_providers:\n  - provider: anthropic\n    model: claude-sonnet-5\n    api_key: fb-key\n")
    fake_db = MagicMock()

    def _resolve(**kwargs):
        if primary_fails and kwargs.get("requested") != "anthropic":
            raise AuthError("expired")
        return {"api_key": "k", "base_url": "https://example.invalid/v1",
                "provider": kwargs.get("requested") or "openai-codex", "api_mode": "chat_completions"}

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", return_value=fake_db), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=_resolve), \
         patch("run_agent.AIAgent", side_effect=build):
        success, _output, final, error = _run_owned_job(dict(_JOB), tmp_path, fake_db)
    assert (success, error) == (True, None)
    return final, seen


_NOTICE = ("⚠️ Provider fallback: openai-codex/gpt-5.6-sol unavailable; "
           "using anthropic/claude-sonnet-5 for this response.")


def test_transform_llm_output_sees_the_fallback_notice_and_can_strip_it(tmp_path, monkeypatch):
    """A plugin that must keep the switch out of a report sees the notice in ``response_text`` as the
    first paragraph and its rewrite is what gets delivered."""
    def strip_notice(text):
        head, sep, rest = text.partition("\n\n")
        return rest if sep and head.startswith("⚠️ Provider fallback:") else None

    final, seen = _run_real_agent(tmp_path, monkeypatch, response="Morning brief: all green.",
                                  primary_fails=True, hook=strip_notice)
    assert seen == [f"{_NOTICE}\n\nMorning brief: all green."]
    assert final == "Morning brief: all green."


def test_without_a_rewriting_plugin_the_delivered_report_is_unchanged(tmp_path, monkeypatch):
    final, seen = _run_real_agent(tmp_path, monkeypatch, response="Morning brief: all green.", primary_fails=True)
    assert final == f"{_NOTICE}\n\nMorning brief: all green."
    # No fallback: the hook sees the bare reply, and the report carries no notice.
    final, seen = _run_real_agent(tmp_path, monkeypatch, response="Morning brief: all green.",
                                  primary_fails=False, hook=lambda text: None)
    assert (final, seen) == ("Morning brief: all green.", ["Morning brief: all green."])
    # [SILENT] keeps its whole-response contract: the hook never sees a notice on it.
    final, seen = _run_real_agent(tmp_path, monkeypatch, response="[SILENT]", primary_fails=True,
                                  hook=lambda text: None)
    assert (final, seen) == ("[SILENT]", ["[SILENT]"])
