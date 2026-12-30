"""
Tests for app/services/observability.py — Langfuse integration.

The pure helpers (client classification, cost breakdown, payload redaction,
generation-kwargs mapping) are tested in isolation here; the Langfuse SDK is
never imported by these tests (the module must import cleanly without the
dependency, and the pure helpers must not touch the SDK).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import contextlib

import pytest
from decimal import Decimal
from types import SimpleNamespace

from app.services.observability import (
    TRACE_IO_PREVIEW_CHARS,
    GenerationRecord,
    StreamingChatOutput,
    build_scores,
    classify_client,
    get_sample_rate,
    record_generation,
    reset_langfuse_cache,
    trace_input_preview,
    trace_output_preview,
)


def _make_record(**overrides):
    base = dict(
        username="alice",
        user_id="42",
        endpoint="/v1/messages",
        backend="vllm",
        model_alias="qwen3.6-27b",
        real_model="real-qwen",
        model_type="llm",
        usage={"input": 1200, "output": 1},
        cost={"input": 0.0012, "output": 0.0, "total": 0.0012},
        output_tokens=1,
        empty_turn=True,
        fallback_reason=None,
        user_agent="claude-cli/1.0 (external, cli)",
    )
    base.update(overrides)
    return GenerationRecord(**base)


class TestClassifyClient:
    """(User-Agent, endpoint, x-app, X-Title) -> the label a client is
    recorded under: a name of its own for every client, never a bucket."""

    def test_claude_code_from_user_agent(self):
        assert classify_client("claude-cli/1.2.3 (external, cli)", "/v1/messages") == "claude-code"
        assert classify_client("claude-code/0.9", "/v1/messages") == "claude-code"

    def test_claude_code_from_x_app_header(self):
        # Even with an unrecognised UA, x-app:cli pins it to Claude Code.
        assert classify_client("python-httpx/0.27", "/v1/messages", x_app="cli") == "claude-code"

    def test_known_tools_from_user_agent(self):
        assert classify_client("Roo-Code/3.1 vscode", "/v1/chat/completions") == "roo-code"
        assert classify_client("RooCode/3.28.0", "/v1/chat/completions") == "roo-code"
        assert classify_client("Kilo-Code/4.90", "/v1/chat/completions") == "kilo-code"
        assert classify_client("codex_cli_rs/0.40.0 (Mac OS 15; arm64)", "/v1/responses") == "codex-cli"

    def test_a_marker_is_not_a_loose_substring(self):
        # "roo" alone used to match: a tool named kangaroo is not Roo Code.
        assert classify_client("kangaroo/1.0", "/v1/chat/completions") == "kangaroo"

    def test_an_unknown_client_keeps_its_own_name(self):
        # The point of the label: what is not on a list still shows up as
        # itself, on whichever endpoint, instead of in a family bucket.
        assert classify_client("python-httpx/0.27.2", "/v1/chat/completions") == "python-httpx"
        assert classify_client("curl/8.5.0", "/v1/messages") == "curl"
        assert classify_client("litellm/1.52.0", "/v1/chat/completions") == "litellm"
        assert classify_client("Go-http-client/2.0", "/v1/embeddings") == "go-http-client"
        assert classify_client("node", "/v1/chat/completions") == "node"
        assert classify_client("opencode/v0.3.1", "/v1/chat/completions") == "opencode"

    def test_sdk_user_agents_name_their_language(self):
        # The SDKs write the language where a version would be.
        assert classify_client("OpenAI/Python 1.40.0", "/v1/chat/completions") == "openai-python"
        assert classify_client("AsyncOpenAI/Python 1.40.0", "/v1/messages") == "openai-python"
        assert classify_client("OpenAI/JS 4.52.0", "/v1/responses") == "openai-js"
        assert classify_client("Anthropic/Python 0.34.0", "/v1/messages") == "anthropic-python"
        assert classify_client("AsyncAnthropic/Python 0.34.0", "/v1/messages") == "anthropic-python"

    def test_a_browser_is_one_label(self):
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36"
        assert classify_client(ua, "/v1/chat/completions") == "browser"

    def test_the_name_a_client_gives_itself_wins(self):
        # An agent that talks through the OpenAI SDK: only X-Title names it.
        assert classify_client("OpenAI/JS 4.52.0", "/v1/chat/completions", x_title="Cline") == "cline"
        assert classify_client("RooCode/3.28.0", "/v1/chat/completions", x_title="Roo Code") == "roo-code"
        # An in-house application, also one built on Claude Code.
        assert classify_client("OpenAI/Python 1.40.0", "/v1/chat/completions", x_title="Invoice Bot") == "invoice-bot"
        assert classify_client(
            "claude-cli/2.1.0 (external, sdk-py)", "/v1/messages", x_app="cli", x_title="review_agent",
        ) == "review-agent"

    def test_the_label_is_a_bounded_slug_of_what_was_sent(self):
        label = classify_client("x" * 500 + "/1.0", "/v1/chat/completions")
        assert label == "x" * 40
        label = classify_client(None, "/v1/chat/completions", x_title="My App <script>alert(1)</script> " + "y" * 90)
        assert len(label) <= 40
        assert label.startswith("my-app-script-alert-1-script")
        assert all(c.isascii() and (c.isalnum() or c in ".-") for c in label)
        assert label == label.lower()

    def test_a_title_with_nothing_usable_is_ignored(self):
        assert classify_client("curl/8.5.0", "/v1/chat/completions", x_title="  ///  ") == "curl"
        assert classify_client("curl/8.5.0", "/v1/chat/completions", x_title="") == "curl"

    def test_endpoint_family_when_there_is_no_user_agent(self):
        assert classify_client(None, "/v1/messages") == "anthropic-sdk"
        assert classify_client("", "/v1/messages/count_tokens") == "anthropic-sdk"
        assert classify_client(None, "/v1/chat/completions") == "openai-compatible"
        assert classify_client(None, "/v1/responses") == "openai-compatible"
        assert classify_client(None, "/v1/embeddings") == "openai-compatible"

    def test_other_when_nothing_matches(self):
        assert classify_client(None, "/v1/unknown") == "other"
        assert classify_client("(compatible)", "/v1/unknown") == "other"


class TestBuildScores:
    """Scores are the statisticable channel (scores-categorical / -numeric)."""

    def _by_name(self, scores):
        return {s["name"]: s for s in scores}

    def test_categorical_booleans_and_client(self):
        scores = build_scores(
            empty_turn=True, fallback_used=False, client="claude-code", output_tokens=42
        )
        by = self._by_name(scores)
        assert by["empty_turn"]["value"] == "true"
        assert by["empty_turn"]["data_type"] == "CATEGORICAL"
        assert by["fallback_used"]["value"] == "false"
        assert by["fallback_used"]["data_type"] == "CATEGORICAL"
        assert by["client"]["value"] == "claude-code"
        assert by["client"]["data_type"] == "CATEGORICAL"

    def test_output_tokens_is_numeric(self):
        by = self._by_name(build_scores(
            empty_turn=False, fallback_used=False, client="other", output_tokens=42
        ))
        assert by["output_tokens"]["value"] == 42
        assert by["output_tokens"]["data_type"] == "NUMERIC"

    def test_all_four_scores_present(self):
        scores = build_scores(
            empty_turn=False, fallback_used=True, client="roo-code", output_tokens=0
        )
        assert {s["name"] for s in scores} == {"empty_turn", "fallback_used", "client", "output_tokens"}

    def test_error_scores(self):
        scores = build_scores(
            empty_turn=False, fallback_used=False, client="claude-code",
            output_tokens=0, is_error=True,
        )
        by = self._by_name(scores)
        assert by["request_error"]["value"] == "true"
        assert by["request_error"]["data_type"] == "CATEGORICAL"
        assert by["client"]["value"] == "claude-code"
        # per-response signals are omitted for errors
        assert "empty_turn" not in by and "output_tokens" not in by


class TestLogError:
    """Failed requests must produce a Langfuse error generation (no DB write)."""

    def test_emits_error_generation(self):
        from app.services import billing

        captured = {}
        with patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", lambda rec: captured.update(rec=rec)):
            billing._log_error(
                SimpleNamespace(id=7, username="bob", display_name="Bob"),
                {"messages": []}, "upstream boom", 502, "qwen", "/v1/messages", "llm",
            )
        rec = captured["rec"]
        assert rec.is_error is True
        assert rec.username == "bob"
        assert "502" in rec.error and "boom" in rec.error
        assert rec.output_tokens == 0

    def test_noop_when_langfuse_unconfigured(self):
        from app.services import billing

        with patch("app.services.billing.get_langfuse", return_value=None), \
             patch("app.services.billing.record_generation") as rg:
            billing._log_error(
                SimpleNamespace(id=7, username="bob", display_name="Bob"),
                {}, "boom", 500, "qwen", "/v1/messages", "llm",
            )
        rg.assert_not_called()

    def _error(self, error, *, capture=False, input_payload=None, status=502):
        from app.services import billing
        from app.services import observability as obs

        captured = {}
        obs.set_request_meta(user_agent="claude-cli", path="/v1/messages")
        if input_payload is not None:
            obs.set_io_input(input_payload)
        with patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", lambda rec: captured.update(rec=rec)), \
             patch("app.services.billing.capture_io_enabled", return_value=capture):
            billing._log_error(
                SimpleNamespace(id=7, username="bob", display_name="Bob"),
                {"messages": []}, error, status, "qwen", "/v1/messages", "llm",
            )
        return captured["rec"]

    def test_a_timeout_is_named(self):
        """An httpx timeout has no message of its own: without its type the
        generation said "502: " and nothing else."""
        import httpx

        assert str(httpx.ReadTimeout("")) == ""
        assert self._error(httpx.ReadTimeout("")).error == "502: ReadTimeout"
        assert self._error(httpx.ConnectTimeout("")).error == "502: ConnectTimeout"
        assert self._error(httpx.PoolTimeout("")).error == "502: PoolTimeout"

    def test_an_exception_with_a_message_keeps_both(self):
        import httpx

        rec = self._error(httpx.ConnectError("All connection attempts failed"))
        assert rec.error == "502: ConnectError: All connection attempts failed"

    def test_an_error_reply_is_recorded_as_its_text(self):
        assert self._error('{"error": "bad request"}', status=400).error == '400: {"error": "bad request"}'

    def test_the_text_is_bounded(self):
        rec = self._error(RuntimeError("x" * 5000))
        assert len(rec.error) <= len("502: ") + 500

    def test_the_input_is_attached_when_capture_is_on(self):
        """What was sent is what one looks for on a request that failed."""
        messages = [{"role": "user", "content": "hello"}]
        rec = self._error("boom", capture=True, input_payload=messages)
        assert rec.input_payload == messages
        assert rec.output_payload is None      # nothing came back

    def test_no_input_without_capture(self):
        rec = self._error("boom", capture=False, input_payload=[{"role": "user", "content": "hello"}])
        assert rec.input_payload is None

    def test_no_input_when_the_forwarder_stashed_none(self):
        assert self._error("boom", capture=True).input_payload is None

    def test_it_is_handed_off_the_event_loop(self):
        # With the input attached the SDK encodes the whole prompt: like a
        # successful request's generation, never on the loop.
        from app.services import billing

        handed = []
        with patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing._submit_background", lambda fn, *args: handed.append((fn, args))):
            billing._log_error(
                SimpleNamespace(id=7, username="bob", display_name="Bob"),
                {}, "boom", 502, "qwen", "/v1/messages", "llm",
            )
        [(fn, (rec,))] = handed
        assert fn is billing.record_generation and rec.is_error is True

    def test_it_reaches_langfuse_as_an_error_with_its_input(self):
        import httpx

        messages = [{"role": "user", "content": "hello"}]
        rec = self._error(httpx.ReadTimeout(""), capture=True, input_payload=messages)
        client = MagicMock()
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(rec)
        kwargs = client.start_observation.call_args.kwargs
        assert kwargs["level"] == "ERROR" and kwargs["status_message"] == "502: ReadTimeout"
        assert kwargs["input"] == messages and kwargs["output"] is None
        assert kwargs["name"] == "/v1/messages"


class TestATimedOutRequestEndToEnd:
    """A request whose downstream times out, through the real path: the
    middleware, auth, the proxy and ``_log_error``."""

    def _call(self, client, side_effect, *, capture: bool):
        from fastapi.testclient import TestClient

        from app.services.observability import RequestMetaMiddleware
        from tests.conftest import auth_header

        captured = []
        messages = [{"role": "user", "content": "what the user asked"}]
        with patch.object(client.__httpx_mock__, "post", side_effect=side_effect), \
             patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", captured.append), \
             patch("app.services.vllm_proxy.capture_io_enabled", return_value=capture), \
             patch("app.services.billing.capture_io_enabled", return_value=capture), \
             TestClient(RequestMetaMiddleware(client.app)) as tc:
            resp = tc.post("/v1/chat/completions", json={"model": "test-llm", "messages": messages},
                           headers=auth_header())
        assert captured, "no generation recorded"
        return resp, captured[-1], messages

    def test_the_generation_names_the_timeout_and_carries_the_input(self, client, test_user):
        import httpx

        resp, rec, messages = self._call(client, httpx.ReadTimeout(""), capture=True)
        assert resp.status_code == 502
        assert rec.is_error is True and rec.error == "502: ReadTimeout"
        assert rec.input_payload == messages and rec.output_payload is None
        # The client is still told the type only, never the downstream's text.
        assert "ReadTimeout" in resp.text and "mock-" not in resp.text

    def test_without_capture_it_carries_no_content(self, client, test_user):
        import httpx

        _, rec, _ = self._call(client, httpx.ReadTimeout(""), capture=False)
        assert rec.error == "502: ReadTimeout" and rec.input_payload is None

    def test_a_failed_request_is_still_not_billed(self, client, db_session, test_user):
        import httpx
        from sqlmodel import select

        from app.models.schema import UsageLog

        self._call(client, httpx.ReadTimeout(""), capture=True)
        db_session.expire_all()
        assert db_session.exec(select(UsageLog)).all() == []


class TestRecordGeneration:
    """The two critical safety properties: no-op when unconfigured, never raises."""

    def test_noop_when_unconfigured(self):
        # get_langfuse() returns None when LANGFUSE_* unset → must do nothing, no raise.
        with patch("app.services.observability.get_langfuse", return_value=None):
            record_generation(_make_record())  # must not raise

    def test_swallows_client_errors(self):
        boom = MagicMock()
        boom.start_observation.side_effect = RuntimeError("langfuse down")
        with patch("app.services.observability.get_langfuse", return_value=boom), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record())  # must not raise — error is swallowed

    def test_emits_generation_and_scores_when_enabled(self):
        client = MagicMock()
        gen = client.start_observation.return_value
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(model_alias="qwen3.6-27b"))

        # generation carries model alias, usage and the gateway's cost breakdown
        kwargs = client.start_observation.call_args.kwargs
        assert kwargs["as_type"] == "generation"
        assert kwargs["model"] == "qwen3.6-27b"
        assert kwargs["usage_details"] == {"input": 1200, "output": 1}
        assert kwargs["cost_details"]["total"] == 0.0012
        # four scores attached (empty_turn / fallback_used / client / output_tokens)
        assert gen.score.call_count == 4
        score_names = {c.kwargs["name"] for c in gen.score.call_args_list}
        assert score_names == {"empty_turn", "fallback_used", "client", "output_tokens"}

    def test_client_score_value_reflects_user_agent(self):
        client = MagicMock()
        gen = client.start_observation.return_value
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(user_agent="claude-cli/1.0", endpoint="/v1/messages"))
        client_score = next(c for c in gen.score.call_args_list if c.kwargs["name"] == "client")
        assert client_score.kwargs["value"] == "claude-code"

    def test_the_client_is_a_tag_as_well_as_a_score(self):
        # A score can be charted, a tag is a filter on the Tracing list:
        # both carry the same label, and the name the client gave itself.
        client = MagicMock()
        gen = client.start_observation.return_value
        seen: dict = {}

        def _propagate(**kw):
            seen.update(kw)
            return contextlib.nullcontext()

        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", _propagate):
            record_generation(_make_record(user_agent="OpenAI/JS 4.52.0", x_title="Cline"))
        client_score = next(c for c in gen.score.call_args_list if c.kwargs["name"] == "client")
        assert client_score.kwargs["value"] == "cline"
        assert "client:cline" in seen["tags"]
        assert "backend:vllm" in seen["tags"]

    def test_the_model_is_on_the_trace_too(self):
        # Langfuse's Users view lists traces only, and the generation's
        # model is not shown there: the trace's own metadata carries it.
        client = MagicMock()
        seen: list[dict] = []

        def _propagate(**kw):
            seen.append(kw)
            return contextlib.nullcontext()

        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", _propagate):
            record_generation(_make_record(model_alias="qwen3.6-27b", real_model="Qwen/Qwen3.6-27B"))
            record_generation(_make_record(model_alias="x" * 500, real_model="", error="502", is_error=True))
        assert seen[0]["metadata"] == {"model": "qwen3.6-27b", "real_model": "Qwen/Qwen3.6-27B"}
        # The generation keeps its own: a report groups by its model.
        first = client.start_observation.call_args_list[0].kwargs
        assert first["model"] == "qwen3.6-27b"
        assert first["metadata"]["real_model"] == "Qwen/Qwen3.6-27B"
        # A failed request too. The SDK drops a trace value over 200
        # characters (or not a string), so it is cut, and an empty one is
        # left out.
        assert seen[1]["metadata"] == {"model": "x" * 200}

    def test_the_client_is_the_generations_version(self):
        # What a report groups by: the Metrics API gives tokens, cost and
        # latency per top-level field of the generation, never per metadata
        # key, per score value or per single tag.
        client = MagicMock()
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(user_agent="OpenAI/Python 1.40.0", x_title="Invoice Bot"))
            record_generation(_make_record(user_agent="claude-cli/2.1.0 (external, cli)", error="502", is_error=True))
        first, second = (c.kwargs for c in client.start_observation.call_args_list)
        assert first["version"] == "invoice-bot"
        assert "client" not in first["metadata"]
        # Failed requests too, so an error rate per client can be read.
        assert second["version"] == "claude-code" and second["level"] == "ERROR"
        # The endpoint stays where it was.
        assert first["name"] == "/v1/messages"

    def test_the_trace_gets_a_preview_of_the_captured_io(self):
        # The Tracing list shows the trace's own input / output, not the
        # generation's: without this the page is blank with capture on.
        client = MagicMock()
        gen = client.start_observation.return_value
        calls = []
        gen.set_trace_io.side_effect = lambda **kw: calls.append(("trace_io", kw))
        gen.end.side_effect = lambda **kw: calls.append(("end", kw))
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(
                input_payload=[{"role": "user", "content": "hi"}],
                output_payload={"role": "assistant", "content": "hello"},
            ))
        # Before end(): a finished span takes no attributes.
        assert [name for name, _ in calls] == ["trace_io", "end"]
        assert calls[0][1] == {"input": "hi", "output": "hello"}
        # The generation holds the content itself, in the endpoint's shape.
        kwargs = client.start_observation.call_args.kwargs
        assert kwargs["input"] == [{"role": "user", "content": "hi"}]
        assert kwargs["output"] == {"role": "assistant", "content": "hello"}

    def test_the_content_is_stored_once(self):
        # A Claude Code request is its system prompt, its tool schemas and
        # the whole conversation: written on the trace as well, every prompt
        # was in Langfuse twice.
        payload = {
            "system": [{"type": "text", "text": "s" * 14_000}],
            "tools": [{"name": f"T{i}", "description": "d" * 3_000} for i in range(18)],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "first question"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "a" * 5_000}]},
                {"role": "user", "content": [{"type": "text", "text": "the newest question"}]},
            ],
        }
        client = MagicMock()
        gen = client.start_observation.return_value
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(input_payload=payload, output_payload=[{"type": "text", "text": "o" * 9_000}]))
        assert client.start_observation.call_args.kwargs["input"] is payload
        on_trace = gen.set_trace_io.call_args.kwargs
        assert on_trace["input"] == "the newest question"
        assert len(on_trace["output"]) < TRACE_IO_PREVIEW_CHARS + 100
        assert on_trace["output"].startswith("o" * TRACE_IO_PREVIEW_CHARS + "… [7000 more characters")

    def test_no_trace_io_without_captured_content(self):
        client = MagicMock()
        gen = client.start_observation.return_value
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record())
        gen.set_trace_io.assert_not_called()

    def test_a_failing_trace_io_still_records_the_generation(self):
        client = MagicMock()
        gen = client.start_observation.return_value
        gen.set_trace_io.side_effect = AttributeError("removed in a later SDK")
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(input_payload="hi", output_payload="hello"))
        gen.end.assert_called_once()
        assert gen.score.call_count == 4

    def test_latency_stamps_span_duration(self):
        # With a measured latency the span END is extended so its duration
        # (Langfuse "Latency") equals the latency; metadata carries the raw ms.
        import time

        client = MagicMock()
        gen = client.start_observation.return_value
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            before = time.time_ns()
            record_generation(_make_record(latency_ms=1500.0))
            after = time.time_ns()

        end_time = gen.end.call_args.kwargs["end_time"]
        # end ≈ now + 1500ms; the span start is ≈ now, so duration ≈ 1.5s.
        assert before + 1_500_000_000 <= end_time <= after + 1_500_000_000
        assert client.start_observation.call_args.kwargs["metadata"]["latency_ms"] == 1500.0

    def test_no_latency_plain_end(self):
        # Without a measured latency the span is ended plainly (no end_time) and
        # no latency_ms leaks into metadata.
        client = MagicMock()
        gen = client.start_observation.return_value
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            record_generation(_make_record(latency_ms=None))
        assert gen.end.call_args.kwargs == {}
        assert "latency_ms" not in client.start_observation.call_args.kwargs["metadata"]


class TestTheTraceKeepsAPreview:
    """With I/O capture on the content is on the generation; the trace has a
    short text of it, for the Tracing list."""

    def test_the_newest_user_turn_in_each_endpoints_shape(self):
        # OpenAI chat
        assert trace_input_preview([
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "1"},
            {"role": "user", "content": [{"type": "text", "text": "two"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
        ]) == "two\n[image_url]"
        # Anthropic Messages, with its system prompt and tools beside
        assert trace_input_preview({
            "system": "s" * 50_000, "tools": [{"name": "Read"}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "fix the test"}]}],
        }) == "fix the test"
        # The Responses API: a string, or items
        assert trace_input_preview("just a string") == "just a string"
        assert trace_input_preview([
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "run it"}]},
        ]) == "run it"

    def test_a_tool_result_is_named_as_one(self):
        # Most of an agent's requests end in a tool's output, not a question.
        assert trace_input_preview([
            {"role": "user", "content": "read the file"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"path": "a.py"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "print(1)"}]}]},
        ]) == "[tool_result] print(1)"
        assert trace_input_preview([
            {"type": "function_call", "name": "shell", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
        ]) == "[tool_result] ok"

    def test_an_image_or_a_file_is_never_copied(self):
        data = "A" * 100_000
        preview = trace_input_preview([{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "document", "source": {"type": "base64", "data": data}},
            {"type": "text", "text": "what is this?"},
        ]}])
        assert preview == "[image]\n[document]\nwhat is this?"

    def test_it_is_cut_and_says_so(self):
        preview = trace_input_preview([{"role": "user", "content": "x" * 10_000}])
        assert preview.startswith("x" * TRACE_IO_PREVIEW_CHARS + "… [8000 more characters")
        assert len(preview) < TRACE_IO_PREVIEW_CHARS + 100
        # Many parts: it stops once there is more than it holds.
        many = [{"type": "text", "text": "y" * 500} for _ in range(1_000)]
        assert len(trace_input_preview([{"role": "user", "content": many}])) < TRACE_IO_PREVIEW_CHARS + 1_000

    def test_the_answer_in_each_endpoints_shape(self):
        # An OpenAI assistant message, with its tool calls
        assert trace_output_preview({
            "role": "assistant", "content": "done", "reasoning_content": "hmm",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": '{"path": "a.py"}'}}],
        }) == 'done\n[tool_use Read] {"path": "a.py"}'
        # Anthropic content blocks: the answer, not the thinking
        assert trace_output_preview([
            {"type": "thinking", "thinking": "let me see", "signature": "sig"},
            {"type": "text", "text": "here it is"},
            {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"path": "a.py"}},
        ]) == 'here it is\n[tool_use Edit] {"path": "a.py"}'
        assert trace_output_preview({"role": "assistant", "content": [{"type": "text", "text": "hi"}]}) == "hi"
        # The Responses API's output items
        assert trace_output_preview([
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "42"}]},
            {"type": "function_call", "name": "shell", "arguments": '{"cmd": "ls"}'},
        ]) == '42\n[tool_use shell] {"cmd": "ls"}'

    def test_a_shape_of_its_own_is_its_json_cut(self):
        # /v1/systemone: {state, questions} in, answers out.
        assert trace_input_preview({"state": {"a": 1}, "questions": ["q"]}) == '{"state": {"a": 1}, "questions": ["q"]}'
        assert trace_output_preview({"q": "yes"}) == '{"q": "yes"}'
        # An answer that is reasoning only still shows something.
        assert "reasoning_content" in trace_output_preview({"role": "assistant", "content": None, "reasoning_content": "r"})

    def test_nothing_in_nothing_out_and_it_never_raises(self):
        assert trace_input_preview(None) is None and trace_output_preview(None) is None

        class Broken(dict):
            def get(self, *a, **kw):
                raise RuntimeError("boom")

        assert trace_input_preview(Broken(messages=[])) is None
        assert trace_output_preview(Broken(content="x")) is None


class TestStreamingChatOutput:
    """Reassembles streamed OpenAI deltas into one assistant message so a
    tool-call-only turn is captured (the empty-output regression guard)."""

    def test_argument_fragments_join_per_index(self):
        acc = StreamingChatOutput()
        acc.add_delta({"tool_calls": [
            {"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"x"'}},
            {"index": 1, "id": "b", "function": {"name": "g", "arguments": "{"}},
        ]})
        for _ in range(3):
            acc.add_delta({"tool_calls": [{"index": 0, "function": {"arguments": ", "}}]})
        acc.add_delta({"tool_calls": [{"index": 1, "function": {"arguments": "}"}}]})
        calls = acc.as_message()["tool_calls"]
        assert [c["function"]["arguments"] for c in calls] == ['{"x", , , ', "{}"]

    def test_text_only(self):
        acc = StreamingChatOutput()
        for piece in ("Hel", "lo ", "world"):
            acc.add_delta({"content": piece})
        assert acc.as_message() == {"role": "assistant", "content": "Hello world"}

    def test_tool_call_only_turn_is_captured(self):
        # The exact case that used to produce an empty Langfuse output: no text,
        # only a streamed tool call (id/name once, arguments in fragments).
        acc = StreamingChatOutput()
        acc.add_delta({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                       "function": {"name": "get_weather", "arguments": ""}}]})
        acc.add_delta({"tool_calls": [{"index": 0, "function": {"arguments": '{"city":'}}]})
        acc.add_delta({"tool_calls": [{"index": 0, "function": {"arguments": '"SF"}'}}]})
        msg = acc.as_message()
        assert msg["role"] == "assistant"
        assert msg["content"] is None
        assert msg["tool_calls"] == [
            {"id": "call_1", "type": "function",
             "function": {"name": "get_weather", "arguments": '{"city":"SF"}'}}
        ]

    def test_parallel_tool_calls_kept_in_index_order(self):
        acc = StreamingChatOutput()
        acc.add_delta({"tool_calls": [{"index": 1, "id": "b", "function": {"name": "two", "arguments": "{}"}}]})
        acc.add_delta({"tool_calls": [{"index": 0, "id": "a", "function": {"name": "one", "arguments": "{}"}}]})
        ids = [tc["id"] for tc in acc.as_message()["tool_calls"]]
        assert ids == ["a", "b"]

    def test_reasoning_and_text(self):
        acc = StreamingChatOutput()
        acc.add_delta({"reasoning_content": "think..."})
        acc.add_delta({"content": "answer"})
        msg = acc.as_message()
        assert msg["reasoning_content"] == "think..."
        assert msg["content"] == "answer"

    def test_nothing_captured_returns_none(self):
        # Empty / role-only deltas → None, so an output is omitted only when the
        # turn truly produced nothing.
        acc = StreamingChatOutput()
        acc.add_delta({"role": "assistant"})
        acc.add_delta({})
        acc.add_delta(None)
        assert acc.as_message() is None


class TestRequestLatency:
    """request_latency_ms() reads the request-start marker set by the middleware."""

    def test_returns_elapsed_after_request_start(self):
        from app.services.observability import request_latency_ms, set_request_meta

        set_request_meta(user_agent="claude-cli", x_app=None, session_id=None)
        ms = request_latency_ms()
        assert ms is not None and ms >= 0.0

    def test_none_when_no_start_marker(self):
        from app.services import observability as obs

        # A meta dict without the start marker (e.g. a path that bypassed the
        # middleware) → no latency rather than a crash.
        token = obs._request_meta.set({"user_agent": None})
        try:
            assert obs.request_latency_ms() is None
        finally:
            obs._request_meta.reset(token)


class TestEmitObservationIO:
    """Phase 2: _emit_observation attaches input/output ONLY when capture is on."""

    def _emit(self, *, capture, output_payload, input_payload):
        from app.services import billing
        from app.services import observability as obs

        captured = {}
        obs.set_request_meta(user_agent="claude-cli", x_app=None, session_id=None)
        if input_payload is not None:
            obs.set_io_input(input_payload)
        zero = Decimal("0")
        with patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", lambda rec: captured.update(rec=rec)), \
             patch("app.services.billing.capture_io_enabled", return_value=capture):
            billing._emit_observation(
                SimpleNamespace(id=42, username="alice", display_name="Alice"),
                "qwen", "llm", 100, 5, "/v1/messages",
                {"real_model": "r"}, 0, "vllm",
                {"input": zero, "output": zero, "cache_read_input_tokens": zero, "total": zero},
                output_payload=output_payload,
            )
        return captured["rec"]

    def test_io_captured_when_enabled(self):
        rec = self._emit(
            capture=True,
            output_payload="The answer is 42.",
            input_payload=[{"role": "user", "content": "hi"}],
        )
        assert rec.input_payload == [{"role": "user", "content": "hi"}]
        assert rec.output_payload == "The answer is 42."

    def test_io_omitted_when_disabled(self):
        rec = self._emit(
            capture=False,
            output_payload="The answer is 42.",
            input_payload=[{"role": "user", "content": "hi"}],
        )
        assert rec.input_payload is None
        assert rec.output_payload is None

    def test_latency_threaded_from_request_meta(self):
        # set_request_meta (called in _emit) stamps the request-start marker, so
        # the emitted record carries a measured latency regardless of capture.
        rec = self._emit(capture=False, output_payload=None, input_payload=None)
        assert rec.latency_ms is not None and rec.latency_ms >= 0.0


class TestCacheWriteUsageDetails:
    def test_cache_writes_reported_and_not_double_counted(self):
        from app.services import billing
        from app.services import observability as obs

        captured = {}
        obs.set_request_meta(user_agent="claude-cli", x_app=None, session_id=None)
        route = {"real_model": "r", "input_price_per_1m": 3.0, "output_price_per_1m": 15.0,
                 "cache_write_input_price_per_1m": 3.75}
        breakdown = billing._calc_cost_breakdown(route, "llm", 1000, 5, 0, 400)
        with patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", lambda rec: captured.update(rec=rec)):
            billing._emit_observation(
                SimpleNamespace(id=42, username="alice", display_name="Alice"),
                "claude", "llm", 1000, 5, "/aws/v1/messages", route, 0, "bedrock",
                breakdown, cache_write_tokens=400,
            )
        rec = captured["rec"]
        assert rec.usage == {"input": 1000, "output": 5,
                             "cache_creation_input_tokens": 400, "total": 1005}
        assert rec.cost["cache_creation_input_tokens"] == 400 * 3.75 / 1_000_000


class TestClientNameEndToEnd:
    """The headers a client sends reach the Langfuse record through the real
    path: middleware → auth → proxy → _log_usage / _log_error."""

    def _post(self, client, headers, downstream):
        from fastapi.testclient import TestClient

        from app.services.observability import RequestMetaMiddleware
        from tests.conftest import auth_header

        captured = []
        app = RequestMetaMiddleware(client.app)
        with patch.object(client.__httpx_mock__, "post", return_value=downstream), \
             patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", captured.append), \
             TestClient(app) as tc:
            resp = tc.post(
                "/v1/chat/completions",
                json={"model": "test-llm", "messages": [{"role": "user", "content": "hi"}]},
                headers={**auth_header(), **headers},
            )
        assert captured, "no generation recorded"
        return resp, captured[-1]

    def test_a_billed_request_carries_the_clients_own_name(self, client, test_user):
        from tests.conftest import make_httpx_response

        ok = make_httpx_response(200, {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        })
        resp, rec = self._post(client, {"User-Agent": "OpenAI/Python 1.40.0", "X-Title": "Invoice Bot"}, ok)
        assert resp.status_code == 200, resp.text
        assert rec.user_agent == "OpenAI/Python 1.40.0"
        assert rec.x_title == "Invoice Bot"
        assert classify_client(rec.user_agent, rec.endpoint, rec.x_app, rec.x_title) == "invoice-bot"

    def test_without_a_title_the_user_agent_names_it(self, client, test_user):
        from tests.conftest import make_httpx_response

        ok = make_httpx_response(200, {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        })
        _, rec = self._post(client, {"User-Agent": "OpenAI/Python 1.40.0"}, ok)
        assert rec.x_title is None
        assert classify_client(rec.user_agent, rec.endpoint, rec.x_app, rec.x_title) == "openai-python"

    def test_a_failed_request_carries_it_too(self, client, test_user):
        from tests.conftest import make_httpx_response

        resp, rec = self._post(
            client, {"User-Agent": "curl/8.5.0", "X-Title": "Invoice Bot"},
            make_httpx_response(400, {"error": {"message": "bad request"}}),
        )
        assert resp.status_code == 400
        assert rec.is_error is True
        assert rec.x_title == "Invoice Bot"


class TestTheEndpointThatWasCalled:
    """The generation is named after the path the client called, as it
    arrived: which endpoints are really used is read off Langfuse. The route
    that served it stays in the metadata."""

    OK = {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }

    def _call(self, client, path: str, body: dict, downstream):
        from fastapi.testclient import TestClient

        from app.services.observability import RequestMetaMiddleware
        from tests.conftest import auth_header

        captured = []
        app = RequestMetaMiddleware(client.app)
        with patch.object(client.__httpx_mock__, "post", return_value=downstream), \
             patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.record_generation", captured.append), \
             TestClient(app) as tc:
            resp = tc.post(path, json=body, headers=auth_header())
        assert captured, "no generation recorded"
        return resp, captured[-1]

    def _emitted(self, rec) -> tuple[dict, dict]:
        """(the generation's kwargs, the trace's attributes) as sent to Langfuse."""
        client, trace = MagicMock(), {}

        def _propagate(**kw):
            trace.update(kw)
            return contextlib.nullcontext()

        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", _propagate):
            record_generation(rec)
        return client.start_observation.call_args.kwargs, trace

    @pytest.mark.parametrize("path", ["/v1/chat/completions", "/chat/completions"])
    def test_the_path_is_recorded_as_it_arrived(self, client, test_user, path):
        from tests.conftest import make_httpx_response

        body = {"model": "test-llm", "messages": [{"role": "user", "content": "hi"}]}
        resp, rec = self._call(client, path, body, make_httpx_response(200, self.OK))
        assert resp.status_code == 200, resp.text
        assert rec.request_path == path
        # The route that served it is one, whichever way it was called.
        assert rec.endpoint == "/v1/chat/completions"
        generation, trace = self._emitted(rec)
        assert generation["name"] == path and trace["trace_name"] == path
        assert generation["metadata"]["endpoint"] == "/v1/chat/completions"

    def test_a_cloud_model_called_through_v1_is_named_v1(self, client, test_user):
        # The Azure proxy serves it; what the client called is /v1.
        azure_reply = MagicMock(status_code=200, text="")
        azure_reply.json.return_value = {
            "id": "resp_test", "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }
        body = {"model": "azure-gpt-4", "messages": [{"role": "user", "content": "hi"}]}
        resp, rec = self._call(client, "/v1/chat/completions", body, azure_reply)
        assert resp.status_code == 200, resp.text
        assert rec.backend == "azure" and rec.endpoint == "/azure/v1/chat/completions"
        assert rec.request_path == "/v1/chat/completions"
        generation, _ = self._emitted(rec)
        assert generation["name"] == "/v1/chat/completions"
        assert generation["metadata"]["endpoint"] == "/azure/v1/chat/completions"

    def test_a_failed_request_is_named_the_same_way(self, client, test_user):
        from tests.conftest import make_httpx_response

        body = {"model": "test-llm", "messages": [{"role": "user", "content": "hi"}]}
        resp, rec = self._call(client, "/chat/completions", body, make_httpx_response(400, {"error": {"message": "bad"}}))
        assert resp.status_code == 400 and rec.is_error is True
        assert rec.request_path == "/chat/completions"
        assert self._emitted(rec)[0]["name"] == "/chat/completions"

    def test_outside_a_request_the_name_is_the_route(self):
        generation, trace = self._emitted(_make_record(endpoint="/v1/messages"))
        assert generation["name"] == "/v1/messages" and trace["trace_name"] == "/v1/messages"

    def test_the_client_label_still_follows_the_route(self):
        # No User-Agent: the family comes from the route, which has its /v1
        # whatever the client called.
        rec = _make_record(endpoint="/v1/messages", request_path="/messages", user_agent=None)
        assert self._emitted(rec)[0]["version"] == "anthropic-sdk"

    def test_only_langfuse_gets_the_path(self, client, db_session, test_user):
        # The usage record and the Prometheus label keep the route: reports
        # and usage_daily are keyed by it.
        from sqlmodel import select

        from app.models.schema import UsageLog
        from tests.conftest import make_httpx_response

        body = {"model": "test-llm", "messages": [{"role": "user", "content": "hi"}]}
        self._call(client, "/chat/completions", body, make_httpx_response(200, self.OK))
        db_session.expire_all()
        assert [row.endpoint for row in db_session.exec(select(UsageLog)).all()] == ["/v1/chat/completions"]


class TestRequestMetaMiddleware:
    """Header capture MUST live in the pure-ASGI middleware: a contextvar set
    in the sync get_current_user dependency runs in a threadpool copy and is
    lost at the _log_usage seam (regression guard for that bug)."""

    def test_sets_meta_from_scope_headers_visible_to_inner_app(self):
        import asyncio

        from app.services.observability import RequestMetaMiddleware, get_request_meta

        seen: dict = {}

        async def inner(scope, receive, send):
            # Same task as the middleware → contextvar must be visible here.
            seen.update(get_request_meta())

        mw = RequestMetaMiddleware(inner)
        scope = {
            "type": "http",
            "headers": [
                (b"user-agent", b"claude-cli/1.0 (external, cli)"),
                (b"x-app", b"cli"),
                (b"x-title", b"Review Agent"),
                (b"x-session-id", b"sess-123"),
            ],
        }

        async def receive():
            return {"type": "http.request"}

        async def send(msg):
            pass

        asyncio.run(mw(scope, receive, send))
        assert seen.get("user_agent") == "claude-cli/1.0 (external, cli)"
        assert seen.get("x_app") == "cli"
        assert seen.get("x_title") == "Review Agent"
        assert seen.get("session_id") == "sess-123"
        assert seen.get("path") is None  # this scope has none

    @pytest.mark.parametrize("sent, session", [
        ({"x-claude-code-session-id": "cc-1"}, "cc-1"),
        ({"x-session-id": "own", "x-claude-code-session-id": "cc-1"}, "own"),
        ({"x-session-id": "", "x-claude-code-session-id": "cc-1"}, "cc-1"),
        ({"x-session-id": "s" * 201}, None),
        ({}, None),
    ])
    def test_the_session_a_client_names(self, sent, session):
        """Claude Code names its conversation in a header of its own: without
        it every request of one conversation stood alone in Langfuse."""
        import asyncio

        from app.services.observability import RequestMetaMiddleware, get_request_meta

        seen: dict = {}

        async def inner(scope, receive, send):
            seen.update(get_request_meta())

        headers = [(k.encode(), v.encode()) for k, v in sent.items()]
        asyncio.run(RequestMetaMiddleware(inner)({"type": "http", "headers": headers}, None, None))
        assert seen["session_id"] == session

    def test_non_http_scope_is_passthrough(self):
        import asyncio

        from app.services.observability import RequestMetaMiddleware

        called = {}

        async def inner(scope, receive, send):
            called["ok"] = True

        mw = RequestMetaMiddleware(inner)

        async def receive():
            return {}

        async def send(msg):
            pass

        asyncio.run(mw({"type": "lifespan"}, receive, send))
        assert called.get("ok") is True


class TestSampleRate:
    """LANGFUSE_SAMPLE_RATE — fraction of requests recorded (0.0–1.0)."""

    def setup_method(self):
        reset_langfuse_cache()

    def teardown_method(self):
        reset_langfuse_cache()

    def test_default_is_record_everything(self, monkeypatch):
        monkeypatch.delenv("LANGFUSE_SAMPLE_RATE", raising=False)
        assert get_sample_rate() == 1.0

    def test_parses_valid_value(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.25")
        assert get_sample_rate() == 0.25

    def test_invalid_value_falls_back_to_one(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "banana")
        assert get_sample_rate() == 1.0

    def test_out_of_range_is_clamped(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1.5")
        assert get_sample_rate() == 1.0
        reset_langfuse_cache()
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "-0.3")
        assert get_sample_rate() == 0.0

    def test_cached_until_reset(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.5")
        assert get_sample_rate() == 0.5
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.9")
        assert get_sample_rate() == 0.5  # still the cached parse
        reset_langfuse_cache()
        assert get_sample_rate() == 0.9

    def test_rate_zero_records_nothing(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.0")
        client = MagicMock()
        with patch("app.services.observability.get_langfuse", return_value=client):
            record_generation(_make_record())
        client.start_observation.assert_not_called()

    def test_rate_one_always_records(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1.0")
        client = MagicMock()
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()), \
             patch("app.services.observability.random.random", side_effect=AssertionError("RNG must not be consulted at rate 1.0")):
            record_generation(_make_record())
        client.start_observation.assert_called_once()

    def test_sdk_sampler_disabled_so_rate_applies_exactly_once(self, monkeypatch):
        # The SDK also reads LANGFUSE_SAMPLE_RATE from env; if it installed its
        # own TraceIdRatioBased sampler on top of the gateway gate the
        # effective rate would be rate², and out-of-range env values would
        # raise at SDK init. get_langfuse must pin the SDK to sample_rate=1.0.
        from app.services.observability import get_langfuse

        monkeypatch.setenv("LANGFUSE_HOST", "http://langfuse.test")
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.5")
        with patch("langfuse.Langfuse") as LF:
            client = get_langfuse()
        assert client is LF.return_value
        assert LF.call_args.kwargs["sample_rate"] == 1.0

    def test_fractional_rate_follows_rng(self, monkeypatch):
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.4")
        client = MagicMock()
        with patch("app.services.observability.get_langfuse", return_value=client), \
             patch("langfuse.propagate_attributes", lambda **kw: contextlib.nullcontext()):
            # draw below the rate -> recorded
            with patch("app.services.observability.random.random", return_value=0.39):
                record_generation(_make_record())
            assert client.start_observation.call_count == 1
            # draw at/above the rate -> skipped
            with patch("app.services.observability.random.random", return_value=0.4):
                record_generation(_make_record())
            assert client.start_observation.call_count == 1


class TestNativeAnthropicCapture:
    """Native /v1/messages SSE → the assistant turn, for I/O capture."""

    def test_reassembles_every_streamed_field(self):
        from app.services.downstream import _NativeAnthropicCapture

        cap = _NativeAnthropicCapture()
        events = [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "thinking", "thinking": ""}},
            *({"type": "content_block_delta", "index": 0,
               "delta": {"type": "thinking_delta", "thinking": t}} for t in ("Let ", "me ", "think")),
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "signature_delta", "signature": "sig"}},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "text", "text": ""}},
            *({"type": "content_block_delta", "index": 1,
               "delta": {"type": "text_delta", "text": t}} for t in ("Hi", " there")),
            {"type": "content_block_start", "index": 2,
             "content_block": {"type": "tool_use", "id": "t1", "name": "Write", "input": {}}},
            *({"type": "content_block_delta", "index": 2,
               "delta": {"type": "input_json_delta", "partial_json": p}} for p in ('{"pa', 'th": "a"}')),
            {"type": "content_block_start", "index": 3,
             "content_block": {"type": "tool_use", "id": "t2", "name": "Noop", "input": {}}},
        ]
        for e in events:
            cap.handle(e)
        expected = {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "Let me think", "signature": "sig"},
            {"type": "text", "text": "Hi there"},
            {"type": "tool_use", "id": "t1", "name": "Write", "input": {"path": "a"}},
            {"type": "tool_use", "id": "t2", "name": "Noop", "input": {}},
        ]}
        assert cap.as_message() == expected
        assert cap.as_message() == expected  # reading it twice changes nothing
