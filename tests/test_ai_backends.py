"""SCOPE-REVISION #9: OIG's own OpenAI-compatible backend. K2b: prompts carry no PII."""
from __future__ import annotations

import json
import logging

import pytest
import voluptuous as vol

from custom_components.oig_cloud.ai.backends import (
    AiBackendError,
    PROMPT_ALLOWED_FIELDS,
    PROVIDERS,
    OpenAiCompatBackend,
    _classify_http_status,
    build_anonymous_prompt,
)
from custom_components.oig_cloud.ai.model_cache import LastWorkingModelCache


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload or {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _Session:
    """Captures the outgoing request so tests can assert on the real body."""
    def __init__(self, resp):
        self._resp = resp
        self.calls = []

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        return self._resp

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return self._resp


def _backend(session, provider="groq", key="gsk_secret0000000000"):
    return OpenAiCompatBackend(
        session=session, base_url=PROVIDERS[provider]["base_url"],
        api_key=key, models=("test-model",),
    )


def test_providers_are_co_equal_with_no_recommended_default():
    """SCOPE-REVISION #8: Groq restricted a legitimate account — no hard default."""
    assert set(PROVIDERS) == {"groq", "nvidia"}
    for spec in PROVIDERS.values():
        assert "base_url" in spec and "key_prefix" in spec
        assert "recommended" not in spec and "default" not in spec


def test_key_prefixes_match_scope_revision_7():
    assert PROVIDERS["groq"]["key_prefix"] == "gsk_"
    assert PROVIDERS["nvidia"]["key_prefix"] == "nvapi-"


def test_classify_429_as_no_credits():
    assert _classify_http_status(429) == "no_credits"


def test_classify_401_as_auth():
    assert _classify_http_status(401) == "auth"
    assert _classify_http_status(403) == "auth"


def test_classify_5xx_as_provider_unreachable():
    assert _classify_http_status(500) == "provider_unreachable"
    assert _classify_http_status(503) == "provider_unreachable"


@pytest.mark.asyncio
async def test_generate_data_sends_key_as_bearer_and_returns_parsed_json():
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    out = await _backend(session).async_generate_data(
        "validate_config", {"capacity_kwh": 15.36}, {"type": "object"})
    assert out == {"ok": True}
    _, _, kw = session.calls[0]
    assert kw["headers"]["Authorization"] == "Bearer gsk_secret0000000000"


@pytest.mark.asyncio
async def test_generate_data_validates_against_schema_success():
    resp = _Resp(200, {"choices": [{"message": {"content": '{"answer": "ok"}'}}]})

    out = await _backend(_Session(resp)).async_generate_data(
        "validate_config", {},
        {"type": "object", "properties": {"answer": {"type": "string"}},
         "required": ["answer"]},
    )

    assert out == {"answer": "ok"}


@pytest.mark.asyncio
async def test_json_schema_number_validation_preserves_decoded_value_type():
    resp = _Resp(200, {"choices": [{"message": {"content": '{"count": 1}'}}]})

    out = await _backend(_Session(resp)).async_generate_data(
        "validate_config", {},
        {"type": "object", "properties": {"count": {"type": "number"}},
         "required": ["count"]},
    )

    assert type(out["count"]) is int


@pytest.mark.asyncio
async def test_generate_data_rejects_response_not_matching_schema():
    resp = _Resp(200, {"choices": [{"message": {"content": '{"answer": 42}'}}]})

    with pytest.raises(AiBackendError) as exc_info:
        await _backend(_Session(resp)).async_generate_data(
            "validate_config", {},
            vol.Schema({vol.Required("answer"): str}),
        )

    assert exc_info.value.code == "invalid_response"


@pytest.mark.asyncio
async def test_invalid_json_from_model_raises_not_returns_garbage():
    resp = _Resp(200, {"choices": [{"message": {"content": "I am not JSON"}}]})
    with pytest.raises(RuntimeError, match="all 1 models"):
        await _backend(_Session(resp)).async_generate_data(
            "validate_config", {"capacity_kwh": 1}, {"type": "object"})


@pytest.mark.asyncio
async def test_http_error_is_surfaced_as_a_soft_failure():
    with pytest.raises(RuntimeError):
        await _backend(_Session(_Resp(401, {}))).async_generate_data(
            "validate_config", {"capacity_kwh": 1}, {"type": "object"})


@pytest.mark.asyncio
async def test_verify_key_probes_models_endpoint():
    session = _Session(_Resp(200, {"data": [{"id": "test-model"}]}))
    assert await _backend(session).async_verify_key() is True
    method, url, _ = session.calls[0]
    assert method == "GET" and url.endswith("/models")


@pytest.mark.asyncio
async def test_generate_data_rejects_free_text_task_before_serializing_request_body():
    resp = _Resp(200, {"choices": [{"message": {"content": "{}"}}]})
    session = _Session(resp)
    leaky_task = "validate install at 50.1219800, 13.9373742, Main Street 42"

    with pytest.raises(ValueError, match="unknown AI task"):
        await _backend(session).async_generate_data(
            leaky_task, {"capacity_kwh": 15.36}, {"type": "object"})

    assert session.calls == []


# --- K2b: anonymity is an ALLOW-LIST, asserted against the OUTGOING BODY ------

_INSTALL = {
    "latitude": 50.1219800, "longitude": 13.9373742,
    "box_id": "2206237016", "email": "martin@example.com",
    "entity_id": "sensor.oig_2206237016_batt_batt_comp_p",
    "kwp": 5.4, "capacity_kwh": 15.36, "declination": 10, "azimuth": 138,
}


def _prompt_keys(prompt: str) -> set:
    """The keys actually interpolated into the prompt body."""
    return {
        line.split("=", 1)[0]
        for line in prompt.splitlines()
        if "=" in line and not line.startswith("task=")
    }


def test_every_key_in_the_prompt_is_on_the_allow_list():
    """K2b, the STRUCTURAL assertion: the prompt cannot contain a key nobody
    approved. A denylist would pass a hard-coded-PII test while leaking any
    field added later; this cannot."""
    prompt = build_anonymous_prompt("validate_config", _INSTALL)
    assert _prompt_keys(prompt) <= PROMPT_ALLOWED_FIELDS
    assert _prompt_keys(prompt)  # …and it is not vacuously empty


def test_an_unknown_field_is_DROPPED_not_sent():
    """The regression a denylist cannot catch: a field invented after this code
    was written. 'phone' is on no denylist anywhere — it must still not ship."""
    leaky = dict(_INSTALL, phone="+420777123456",
                 installation_name="Chata Krkonose", customer_id="CUST-99")
    prompt = build_anonymous_prompt("validate_config", leaky)
    assert _prompt_keys(prompt) <= PROMPT_ALLOWED_FIELDS
    for leaked in ("phone", "installation_name", "customer_id",
                   "+420777123456", "Chata Krkonose", "CUST-99"):
        assert leaked not in prompt


def test_the_allow_list_itself_carries_nothing_identifying():
    """Guards the allow-list against a careless future addition."""
    for banned in ("latitude", "longitude", "box_id", "email", "entity_id",
                   "name", "address", "phone", "customer_id"):
        assert banned not in PROMPT_ALLOWED_FIELDS


def test_anonymous_prompt_keeps_the_numbers_and_drops_the_identity():
    prompt = build_anonymous_prompt("validate_config", _INSTALL)
    # the ratios the task actually needs survive…
    assert "5.4" in prompt and "15.36" in prompt
    # …every identifying value is gone (K2b: real values from the fixture)
    for pii in ("50.1219800", "13.9373742", "50.12198", "2206237016",
                "martin@example.com", "sensor.oig_"):
        assert pii not in prompt


@pytest.mark.asyncio
async def test_no_pii_reaches_the_wire():
    """Assert on the REAL request body — F1-DESIGN §10 / codex 'anonymity' finding.

    Drives the LIVE generate path with a raw, unfiltered install mapping (the
    shape ai_task.py's OIG-backend branch would hand over) — NOT a
    pre-anonymized prompt — so this proves the boundary itself enforces the
    allow-list, not merely that build_anonymous_prompt works in isolation.
    Structural, not a PII spot-check: every key on the wire is allow-listed.
    """
    resp = _Resp(200, {"choices": [{"message": {"content": "{}"}}]})
    session = _Session(resp)
    leaky = dict(_INSTALL, phone="+420777123456", customer_id="CUST-99")
    await _backend(session).async_generate_data("validate_config", leaky, {"type": "object"})
    _, _, kw = session.calls[0]
    body = json.dumps(kw["json"])

    sent = kw["json"]["messages"][0]["content"]
    assert _prompt_keys(sent) <= PROMPT_ALLOWED_FIELDS

    for pii in ("50.1219800", "13.9373742", "2206237016", "martin@example.com",
                "sensor.oig_", "+420777123456", "CUST-99"):
        assert pii not in body


# --- Stage C1 Task 2: same-provider failover loop ---------------------------

@pytest.mark.asyncio
async def test_failover_tries_next_model_on_http_error(monkeypatch):
    calls = []

    class _Resp:
        def __init__(self, status, body=None):
            self.status = status
            self._body = body

        async def __aenter__(self): return self

        async def __aexit__(self, *a): return False

        async def json(self): return self._body

    class _Session:
        def post(self, url, headers, json, timeout):
            calls.append(json["model"])
            if json["model"] == "model-a":
                return _Resp(500)
            return _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

        def get(self, *a, **kw): raise AssertionError("verify not used here")

    backend = OpenAiCompatBackend(
        session=_Session(), base_url="https://x", api_key="k",
        models=("model-a", "model-b"))
    result = await backend.async_generate_data("validate_config", {"capacity_kwh": 10}, {})
    assert result == {"ok": True}
    assert calls == ["model-a", "model-b"]


@pytest.mark.asyncio
async def test_failover_tries_next_model_on_invalid_json():
    calls = []

    class _Resp:
        def __init__(self, status, body=None):
            self.status = status
            self._body = body

        async def __aenter__(self): return self

        async def __aexit__(self, *a): return False

        async def json(self): return self._body

    class _Session:
        def post(self, url, headers, json, timeout):
            calls.append(json["model"])
            if json["model"] == "model-a":
                return _Resp(200, {"choices": [{"message": {"content": "not json"}}]})
            return _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

        def get(self, *a, **kw): raise AssertionError("verify not used here")

    backend = OpenAiCompatBackend(
        session=_Session(), base_url="https://x", api_key="k",
        models=("model-a", "model-b"))
    result = await backend.async_generate_data("validate_config", {"capacity_kwh": 10}, {})
    assert result == {"ok": True}
    assert calls == ["model-a", "model-b"]


@pytest.mark.asyncio
async def test_failover_exhausts_chain_and_raises_classified_error():
    class _Resp:
        def __init__(self, status):
            self.status = status

        async def __aenter__(self): return self

        async def __aexit__(self, *a): return False

        async def json(self): return {}

    class _Session:
        def post(self, url, headers, json, timeout):
            return _Resp(500)

        def get(self, *a, **kw): raise AssertionError("verify not used here")

    backend = OpenAiCompatBackend(
        session=_Session(), base_url="https://x", api_key="k",
        models=("m1", "m2", "m3"))
    with pytest.raises(RuntimeError, match="all 3 models"):
        await backend.async_generate_data("validate_config", {"capacity_kwh": 10}, {})


@pytest.mark.asyncio
async def test_chain_exhausted_raises_with_the_last_models_classification():
    class _Resp:
        def __init__(self, status):
            self.status = status

        async def __aenter__(self): return self

        async def __aexit__(self, *a): return False

        async def json(self): return {}

    class _Session:
        def post(self, url, headers, json, timeout):
            if json["model"] == "model-a":
                return _Resp(500)
            return _Resp(429)

        def get(self, *a, **kw): raise AssertionError("verify not used here")

    backend = OpenAiCompatBackend(
        session=_Session(), base_url="https://x", api_key="k",
        models=("model-a", "model-b"))

    with pytest.raises(AiBackendError) as exc:
        await backend.async_generate_data("validate_config", {"capacity_kwh": 10}, {})

    assert exc.value.code == "no_credits"


@pytest.mark.asyncio
async def test_classified_error_does_not_include_raw_429_body_or_key():
    fake_key = "gsk_DO_NOT_LEAK_1234567890"

    class _Resp:
        status = 429

        async def __aenter__(self): return self

        async def __aexit__(self, *a): return False

        async def json(self):
            return {"error": f"quota exhausted for {fake_key}"}

    backend = OpenAiCompatBackend(
        session=_Session(_Resp()), base_url="https://x", api_key=fake_key,
        models=("model-a",))

    with pytest.raises(AiBackendError) as exc:
        await backend.async_generate_data("validate_config", {"capacity_kwh": 10}, {})

    assert exc.value.code == "no_credits"
    assert fake_key not in str(exc.value)


@pytest.mark.asyncio
async def test_single_model_backend_still_works_shape_compat():
    """A 1-element models tuple behaves like today's single-model backend."""
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session, base_url="https://x", api_key="k",
        models=("single-model",))
    out = await backend.async_generate_data(
        "validate_config", {"capacity_kwh": 15.36}, {"type": "object"})
    assert out == {"ok": True}


@pytest.mark.asyncio
async def test_cached_model_success_refreshes_cache_ttl():
    now = [0.0]
    cache = LastWorkingModelCache(now=lambda: now[0], ttl_seconds=60)
    cache.set("entry1", "groq", "cached-model")
    now[0] = 59.0

    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session, base_url="https://x", api_key="k",
        models=("chain-head",), entry_id="entry1", provider="groq",
        model_cache=cache,
    )

    assert await backend.async_generate_data("validate_config", {"capacity_kwh": 10}, {}) == {"ok": True}
    assert session.calls[0][2]["json"]["model"] == "cached-model"

    now[0] = 61.0
    assert cache.get("entry1", "groq") == "cached-model"


# --- Groq validate_config fix (2026-08-01): json keyword + reasoning scope ---

def test_validate_config_prompt_carries_json_keyword_and_findings_shape():
    """Groq rejects response_format=json_object unless the messages contain the
    word 'json' (HTTP 400); the model also needs the findings shape to satisfy
    the schema. build_anonymous_prompt must supply both, as constant text."""
    prompt = build_anonymous_prompt("validate_config", {"capacity_kwh": 15.36})
    assert "json" in prompt.lower()
    assert "findings" in prompt


@pytest.mark.asyncio
async def test_groq_qwen_model_disables_reasoning():
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session, base_url=PROVIDERS["groq"]["base_url"],
        api_key="gsk_x", models=("qwen/qwen3.6-27b",), provider="groq")
    await backend.async_generate_data("validate_config", {}, {"type": "object"})
    assert session.calls[0][2]["json"]["reasoning_effort"] == "none"


@pytest.mark.asyncio
async def test_groq_non_reasoning_model_omits_reasoning_effort():
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session, base_url=PROVIDERS["groq"]["base_url"],
        api_key="gsk_x", models=("llama-3.3-70b-versatile",), provider="groq")
    await backend.async_generate_data("validate_config", {}, {"type": "object"})
    assert "reasoning_effort" not in session.calls[0][2]["json"]


@pytest.mark.asyncio
async def test_non_groq_qwen_override_never_gets_reasoning_effort():
    """A qwen id selected on NVIDIA must not receive Groq's reasoning_effort —
    it is a Groq-specific param another backend can reject (review 2026-08-01)."""
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session, base_url=PROVIDERS["nvidia"]["base_url"],
        api_key="nvapi-x", models=("qwen/qwen3-next",), provider="nvidia")
    await backend.async_generate_data("validate_config", {}, {"type": "object"})
    assert "reasoning_effort" not in session.calls[0][2]["json"]


@pytest.mark.asyncio
async def test_leading_think_block_is_stripped_before_json_parse():
    content = '<think>reasoning here</think>{"ok": true}'
    resp = _Resp(200, {"choices": [{"message": {"content": content}}]})
    out = await _backend(_Session(resp)).async_generate_data(
        "validate_config", {}, {"type": "object"})
    assert out == {"ok": True}


@pytest.mark.asyncio
async def test_think_literal_inside_json_value_is_preserved():
    """No leading <think> block -> content is parsed as-is; a '</think>' that is
    a legitimate JSON string value must never trigger the strip."""
    content = '{"note": "use </think> carefully"}'
    resp = _Resp(200, {"choices": [{"message": {"content": content}}]})
    out = await _backend(_Session(resp)).async_generate_data(
        "validate_config", {}, {"type": "object"})
    assert out == {"note": "use </think> carefully"}


@pytest.mark.asyncio
async def test_groq_provider_with_overridden_base_url_gets_no_reasoning_effort():
    """base_url is overridable; a groq-labelled backend pointed at a non-Groq
    host must not receive Groq's reasoning_effort (review 2026-08-01)."""
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session, base_url="https://example.internal/v1",
        api_key="gsk_x", models=("qwen/qwen3.6-27b",), provider="groq")
    await backend.async_generate_data("validate_config", {}, {"type": "object"})
    assert "reasoning_effort" not in session.calls[0][2]["json"]


@pytest.mark.asyncio
async def test_groq_lookalike_hostname_gets_no_reasoning_effort_for_json():
    """A hostname containing api.groq.com is not the canonical Groq host."""
    resp = _Resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})
    session = _Session(resp)
    backend = OpenAiCompatBackend(
        session=session,
        base_url="https://api.groq.com.attacker.example/v1",
        api_key="gsk_x",
        models=("qwen/qwen3.6-27b",),
        provider="groq",
    )

    await backend.async_generate_data("validate_config", {}, {"type": "object"})

    assert "reasoning_effort" not in session.calls[0][2]["json"]


@pytest.mark.asyncio
async def test_groq_lookalike_hostname_gets_no_reasoning_effort_for_text():
    """The text path applies the same exact-host boundary as the JSON path."""
    session = _Session(_Resp(200, {}))
    backend = OpenAiCompatBackend(
        session=session,
        base_url="https://api.groq.com.attacker.example/v1",
        api_key="gsk_x",
        models=("qwen/qwen3.6-27b",),
        provider="groq",
    )

    await backend.async_generate_text("system", "user")

    assert "reasoning_effort" not in session.calls[0][2]["json"]


@pytest.mark.asyncio
async def test_text_path_logs_each_failed_model_with_its_code_and_no_secret(caplog):
    """Live 2026-11-05: the advisor got None three times with nothing in the
    log — which model failed, and why, must be visible (never the key)."""
    session = _Session(_Resp(429, {}))
    backend = OpenAiCompatBackend(
        session=session, base_url="https://api.groq.com/openai/v1",
        api_key="gsk_SecretValue123", models=("m-one", "m-two"), provider="groq")
    with caplog.at_level(logging.WARNING):
        assert await backend.async_generate_text("system", "user") is None
    text = caplog.text
    assert "m-one" in text and "m-two" in text
    assert "no_credits" in text or "rate" in text or "429" in text
    assert "gsk_SecretValue123" not in text


class _ErrResp:
    def __init__(self, status, body):
        self.status = status
        self._body = body
        self.headers = {}

    async def json(self, **_kw):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


@pytest.mark.asyncio
async def test_text_failure_log_names_http_status_and_provider_error_code(caplog):
    """invalid_response alone hid WHY the primary Groq model fails: the log
    must carry the HTTP status and the provider's own error code."""
    body = {"error": {"message": "The model `m-one` has been decommissioned. key gsk_Leak",
                      "type": "invalid_request_error", "code": "model_decommissioned"}}
    backend = OpenAiCompatBackend(
        session=_Session(_ErrResp(400, body)), base_url="https://api.groq.com/openai/v1",
        api_key="gsk_SecretValue123", models=("m-one",), provider="groq")
    with caplog.at_level(logging.WARNING):
        await backend.async_generate_text("system", "user")
    assert "http=400" in caplog.text
    assert "model_decommissioned" in caplog.text
    assert "gsk_" not in caplog.text            # provider message is never logged


@pytest.mark.asyncio
async def test_text_failure_log_survives_a_junk_error_body(caplog):
    backend = OpenAiCompatBackend(
        session=_Session(_ErrResp(404, ["not", "a", "dict"])), base_url="https://api.groq.com/openai/v1",
        api_key="gsk_x", models=("m-one",), provider="groq")
    with caplog.at_level(logging.WARNING):
        assert await backend.async_generate_text("system", "user") is None
    assert "http=404" in caplog.text


# 2027-01-01: Groq's free plan allows 8,000 tokens a minute and refused every
# advisor request with 413, while the second model of the chain no longer existed.


@pytest.mark.asyncio
async def test_size_refusal_logs_the_two_numbers_and_nothing_else(caplog):
    body = {"error": {"message": "Request too large for model `m-one` in organization `org_secret` on "
                      "tokens per minute (TPM): Limit 8000, Requested 9120, please reduce",
                      "type": "tokens", "code": "rate_limit_exceeded"}}
    backend = OpenAiCompatBackend(
        session=_Session(_ErrResp(413, body)), base_url=PROVIDERS["groq"]["base_url"],
        api_key="gsk_x", models=("m-one",), provider="groq")
    with caplog.at_level(logging.WARNING):
        assert await backend.async_generate_text("system", "user") is None
    assert "limit=8000 requested=9120" in caplog.text
    assert "org_secret" not in caplog.text


class _TextResp(_ErrResp):
    def __init__(self, text):
        super().__init__(200, None)
        raw = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
        # Like a network stream: a read returns only the part that has arrived.
        parts = [raw[:25], raw[25:]]

        async def read(_limit):
            return parts.pop(0) if parts else b""

        self.content = type("_Content", (), {"read": staticmethod(read)})()


class _ByModel(_Session):
    def __init__(self, responses):
        super().__init__(None)
        self._responses = responses

    def post(self, url, **kw):
        self.calls.append(kw["json"])
        return self._responses[kw["json"]["model"]]


@pytest.mark.asyncio
async def test_an_empty_answer_lets_the_next_model_try_and_the_answer_has_a_limit():
    session = _ByModel({"qwen/a": _TextResp("  "), "openai/gpt-oss-20b": _TextResp("rada")})
    backend = OpenAiCompatBackend(
        session=session, base_url=PROVIDERS["groq"]["base_url"], api_key="gsk_x",
        models=("qwen/a", "openai/gpt-oss-20b"), provider="groq")

    assert await backend.async_generate_text("system", "user") == "rada"

    assert [call["reasoning_effort"] for call in session.calls] == ["none", "low"]
    assert all(0 < call["max_completion_tokens"] <= 2000 for call in session.calls)


@pytest.mark.asyncio
async def test_a_custom_host_gets_no_groq_fields():
    session = _ByModel({"m": _TextResp("rada")})
    backend = OpenAiCompatBackend(
        session=session, base_url="https://example.test/v1", api_key="x",
        models=("m",), provider="groq")

    assert await backend.async_generate_text("system", "user") == "rada"
    assert set(session.calls[0]) == {"model", "messages", "temperature"}


@pytest.mark.asyncio
async def test_a_model_that_finds_the_question_too_long_gets_a_shorter_one():
    class _Limited(_Session):
        def post(self, url, **kw):
            self.calls.append(kw["json"]["messages"][1]["content"])
            fits = len(self.calls[-1]) < 20
            return _TextResp("rada") if fits else _ErrResp(413, {"error": {"code": "rate_limit_exceeded"}})

    session = _Limited(None)
    backend = OpenAiCompatBackend(
        session=session, base_url=PROVIDERS["groq"]["base_url"], api_key="gsk_x",
        models=("qwen/a", "openai/gpt-oss-20b"), provider="groq")

    assert await backend.async_generate_text("system", ["x" * 40, "x" * 30, "x" * 10, "x"]) == "rada"
    assert [len(text) for text in session.calls] == [40, 30, 10]
