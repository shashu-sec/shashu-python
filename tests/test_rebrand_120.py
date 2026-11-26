"""SDK 1.2.0 rebrand: error prefix, state keys, shashu_sk_, no-trustgate guard."""

from __future__ import annotations

import tarfile
import zipfile
from pathlib import Path

import httpx
import pytest
import respx

from shashu import Shashu, ShashuAuthenticationError
from shashu.exceptions import _PROVIDER_ERROR_PREFIX
from shashu.middleware.crewai import init_shashu_crew_state
from shashu.middleware.langgraph import init_shashu_state, node_span

REPO = Path(__file__).resolve().parents[1]
BASE = "https://gateway.example"
CHAT_URL = f"{BASE}/v1/chat/completions"
KEY = "shashu_sk_rebrand_test_key_not_live"

_COPYRIGHT = "Trustgate AI LLC"
_OLD_PREFIX = "Trust" + "Gate Provider Error:"
_RETIRED_SK = "tg" + "_sk_"


def test_a_new_prefix_is_classified_as_provider_passthrough():
    assert _PROVIDER_ERROR_PREFIX == "SHASHU Provider Error:"
    err = ShashuAuthenticationError(
        "SHASHU Provider Error: upstream refused the stored credential",
        status_code=401,
        type="authentication_error",
    )
    assert err.is_provider_passthrough is True
    legacy = ShashuAuthenticationError(
        _OLD_PREFIX + " upstream refused",
        status_code=401,
        type="invalid_request_error",
    )
    assert legacy.is_provider_passthrough is False


@respx.mock
def test_a_http_passthrough_raises_authentication_passthrough():
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            401,
            json={
                "error": {
                    "message": "SHASHU Provider Error: Invalid API key",
                    "type": "authentication_error",
                    "code": "401",
                },
                "choices": [],
            },
        )
    )
    with Shashu(base_url=BASE, api_key=KEY, retry_policy=None) as client:
        with pytest.raises(ShashuAuthenticationError) as ei:
            client.chat.completions.create(
                model="mock", messages=[{"role": "user", "content": "hi"}]
            )
    assert ei.value.is_provider_passthrough
    assert str(ei.value).startswith("SHASHU Provider Error:")


def test_b_framework_state_uses_shashu_keys():
    state = init_shashu_state({})
    assert "shashu_session_id" in state and state["shashu_session_id"]
    assert "shashu_trace_id" in state and state["shashu_trace_id"]
    retired_session = "trustgate" + "_session_id"
    retired_trace = "trustgate" + "_trace_id"
    assert retired_session not in state
    assert retired_trace not in state
    crew = init_shashu_crew_state({})
    assert "shashu_session_id" in crew


@respx.mock
def test_b_framework_state_rides_shashu_headers():
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "c",
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "index": 0}
                ],
            },
        )
    )
    state = init_shashu_state({})
    with node_span(state, "planner"):
        with Shashu(base_url=BASE, api_key=KEY, retry_policy=None) as client:
            client.chat.completions.create(
                model="mock", messages=[{"role": "user", "content": "hi"}]
            )
    req = respx.calls.last.request
    assert req.headers["x-shashu-trace-id"] == state["shashu_trace_id"]
    assert req.headers["x-shashu-session-id"] == state["shashu_session_id"]


@respx.mock
def test_c_authorization_sends_shashu_sk():
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "c",
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "index": 0}
                ],
            },
        )
    )
    with Shashu(base_url=BASE, api_key=KEY, retry_policy=None) as client:
        client.chat.completions.create(
            model="mock", messages=[{"role": "user", "content": "hi"}]
        )
    assert respx.calls.last.request.headers["authorization"] == f"Bearer {KEY}"
    assert KEY.startswith("shashu_sk_")
    assert not KEY.startswith(_RETIRED_SK)


def _scan_text(label: str, text: str, hits: list[str]) -> None:
    import re

    stripped = re.sub(re.escape(_COPYRIGHT), "", text, flags=re.IGNORECASE)
    for m in re.finditer(r"trustgate", stripped, flags=re.IGNORECASE):
        snippet = stripped[max(0, m.start() - 12) : m.end() + 24]
        hits.append(f"{label}:{m.start()}:{snippet!r}")


def test_d_no_trustgate_in_shipped_tree():
    hits: list[str] = []
    shipped = [
        REPO / "README.md",
        REPO / "CHANGELOG.md",
        REPO / "NOTICE",
        REPO / "LICENSE",
        REPO / "pyproject.toml",
    ]
    for p in shipped:
        if p.exists():
            _scan_text(str(p.relative_to(REPO)), p.read_text(encoding="utf-8"), hits)
    src = REPO / "src" / "shashu"
    for p in src.rglob("*"):
        if p.is_file() and p.suffix in {".py", ".md", ".txt"}:
            _scan_text(str(p.relative_to(REPO)), p.read_text(encoding="utf-8"), hits)
    contracts = REPO / "contracts"
    if contracts.exists():
        for p in contracts.rglob("*"):
            if p.is_file() and p.suffix in {".md", ".json"}:
                _scan_text(
                    str(p.relative_to(REPO)), p.read_text(encoding="utf-8"), hits
                )
    examples = REPO / "examples"
    if examples.exists():
        for p in examples.rglob("*"):
            if p.is_file() and p.suffix in {".py", ".md"}:
                _scan_text(
                    str(p.relative_to(REPO)), p.read_text(encoding="utf-8"), hits
                )
    assert hits == []


def test_d_no_trustgate_in_sdist_if_present():
    dist = REPO / "dist"
    sdists = list(dist.glob("*.tar.gz")) if dist.exists() else []
    if not sdists:
        pytest.skip("no sdist built yet")
    hits: list[str] = []
    with tarfile.open(sdists[0]) as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            f = tf.extractfile(m)
            if f is None:
                continue
            raw = f.read()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            _scan_text(m.name, text, hits)
    assert hits == []


def test_d_no_trustgate_in_wheel_if_present():
    dist = REPO / "dist"
    wheels = list(dist.glob("*.whl")) if dist.exists() else []
    if not wheels:
        pytest.skip("no wheel built yet")
    hits: list[str] = []
    with zipfile.ZipFile(wheels[0]) as zf:
        for name in zf.namelist():
            if name.endswith("/"):
                continue
            raw = zf.read(name)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            _scan_text(name, text, hits)
    assert hits == []
