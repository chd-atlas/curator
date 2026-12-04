"""The identity preflight: before ``ask`` sends a llama.cpp role anything, the server's
``GET /props`` must report the configuration the role's ``model_key`` records.

``GOOD`` is what run 3's server reports (fields as llama-server b12246's ``/props`` names them;
``build_info`` as the image's shallow clone reports it). The pure checks run on it, the
preflight on a fake ``get``, and two tests start the stub ``llama-server``: over TCP for
``ask`` end to end, and on a Unix socket (``--host <path>.sock``, the only way the service's
server listens) for the stub's own mode.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from chd_curator.ask import AskUsageError, ask
from chd_curator.backends.base import BackendError, ConfigurationError, TransientError
from chd_curator.backends.openai_compat import OpenAICompat
from chd_curator.jobs import free_port, healthy
from chd_curator.register import find_entry, load_register
from chd_curator.server_identity import identity_problems, props_url
from chd_curator.site import BackendSpec, Site, model_key

HERE = Path(__file__).resolve().parent
STUB = HERE / "fakes" / "llama_server.py"
RULES_ROOT = HERE / "fixtures" / "roles"
REGISTER = load_register()
RUN3 = find_entry("triage-screen", "deepseek-v4-flash-cpu-think", REGISTER)
WEIGHT = "/w/DeepSeek-V4-Flash-0731-MXFP4-00001-of-00002.gguf"
KEY = "zz-distinctive-secret-7c1"


def run3_spec(
    base_url: str = "http://127.0.0.1:9/v1", key_env: str | None = None, **transport: Any
) -> BackendSpec:
    """A site role copying run 3's entry (kind, model, every setting) plus transport only."""
    settings = {**RUN3.backend["settings"], "base_url": base_url, **transport}
    return BackendSpec(
        "run3", RUN3.backend["kind"], RUN3.backend["model"], settings, 8192, 4, key_env
    )


RUN3_SPEC = run3_spec()
GOOD: dict[str, Any] = {
    "model_alias": RUN3.model_key,
    "total_slots": 4,
    "default_generation_settings": {"n_ctx": 8192},
    "model_path": WEIGHT,
    "build_info": "b1-78ffbaa",
}
MISSING = object()


def edited(mapping: Mapping[str, Any], dotted: str, value: Any) -> dict[str, Any]:
    """A copy of ``mapping`` with the value at ``dotted`` replaced or, for ``MISSING``, removed."""
    out: dict[str, Any] = json.loads(json.dumps(mapping))
    *path, last = dotted.split(".")
    where = out
    for part in path:
        where = where[part]
    if value is MISSING:
        del where[last]
    else:
        where[last] = value
    return out


# ---- the check ---------------------------------------------------------------------------------


def test_run_3s_server_matches() -> None:
    assert model_key(RUN3_SPEC) == RUN3.model_key
    assert RUN3.model_key == "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@cdb887cf78a0"
    assert identity_problems(GOOD, RUN3_SPEC, None) == []


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        # run 2's key: the same weights with reasoning off
        ("model_alias", "openai_compat:DeepSeek-V4-Flash-0731-MXFP4@3c272a01d12a", "model_alias"),
        ("total_slots", 2, "total_slots"),
        ("total_slots", "4", "total_slots"),
        ("default_generation_settings.n_ctx", 4096, "n_ctx"),
        ("default_generation_settings.n_ctx", 8192.0, "n_ctx"),
        ("default_generation_settings", [8192], "n_ctx"),
        ("build_info", "b12246-1234567", "build_info"),
        ("build_info", "unknown", "build_info"),
        ("build_info", "b1-78ffba", "build_info"),  # six hex digits: too short to name a commit
        ("build_info", "b1-78ffbaa\n", "build_info"),
        ("build_info", 1, "build_info"),
        ("model_path", "/w/DeepSeek-V4-Flash-0731-MXFP4-00002-of-00002.gguf", "model_path"),
        ("model_path", None, "model_path"),
        ("model_alias", MISSING, "model_alias"),
        ("total_slots", MISSING, "total_slots"),
        ("default_generation_settings.n_ctx", MISSING, "n_ctx"),
        ("default_generation_settings", MISSING, "n_ctx"),
        ("model_path", MISSING, "model_path"),
        ("build_info", MISSING, "build_info"),
    ],
)
def test_each_mismatch_is_one_problem_naming_its_field(field: str, value: Any, named: str) -> None:
    problems = identity_problems(edited(GOOD, field, value), RUN3_SPEC, None)
    assert len(problems) == 1 and named in problems[0], problems


@pytest.mark.parametrize(
    ("setting", "edit", "value"),
    [
        ("settings.slots", "slots", MISSING),
        ("settings.slots", "slots", 0),
        ("settings.context_per_slot", "context_per_slot", MISSING),
        ("settings.context_per_slot", "context_per_slot", "8192"),
        ("settings.engine.commit", "engine.commit", MISSING),
        ("settings.engine.commit", "engine.commit", ""),
        ("settings.weights.files", "weights.files", []),
        ("settings.weights.files", "weights.files", [{"name": "…"}]),  # nothing after the "…"
    ],
)
def test_a_role_without_slots_or_another_checked_setting_cannot_be_checked(
    setting: str, edit: str, value: Any
) -> None:
    """The brief's ``test_a_role_without_slots_cannot_be_checked``, over every role setting the
    check reads. The server's alias is the edited role's own key, so the role's gap is the only
    problem; a check that compared the server's value with nothing would name the server's
    field instead (and a bare "…" would match every file name)."""
    spec = BackendSpec(
        "run3", "openai_compat", RUN3_SPEC.model, edited(RUN3_SPEC.settings, edit, value),
        8192, 4, None,
    )  # fmt: skip
    problems = identity_problems({**GOOD, "model_alias": model_key(spec)}, spec, None)
    assert len(problems) == 1 and setting in problems[0], problems


def test_props_url() -> None:
    assert props_url("http://127.0.0.1:9/v1/") == "http://127.0.0.1:9/props"
    assert props_url("http://127.0.0.1:9/v1") == "http://127.0.0.1:9/props"
    with pytest.raises(BackendError, match="/v1"):
        props_url("http://h/api")
    with pytest.raises(BackendError, match=r"^run3: .*/v1"):
        OpenAICompat(run3_spec("http://h/api"), get=FakeGet()).preflight()


# ---- the preflight, on a fake get --------------------------------------------------------------


class FakeGet:
    """A GET transport: replies in order (a tuple or an exception to raise); calls recorded."""

    def __init__(self, *replies: tuple[int, dict[str, str], bytes] | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, str], float]] = []

    def __call__(
        self, url: str, headers: Mapping[str, str], timeout: float
    ) -> tuple[int, Mapping[str, str], bytes]:
        self.calls.append((url, dict(headers), timeout))
        if not self.replies:
            pytest.fail(f"unexpected request: {url}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(payload: Mapping[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return 200, {}, json.dumps(payload).encode()


@pytest.mark.parametrize(
    "settings",
    [
        {"base_url": "https://api.example/v1"},
        {"base_url": "http://h/v1", "engine": {"name": "vllm"}},
    ],
)
def test_a_hosted_api_role_is_not_checked(settings: dict[str, Any]) -> None:
    get = FakeGet()
    spec = BackendSpec("hosted", "openai_compat", "m", settings, 1000, 1, None)
    OpenAICompat(spec, get=get).preflight()
    assert get.calls == []


@pytest.mark.parametrize(
    "reply",
    [
        (503, {}, b'{"error": {"code": 503, "message": "Loading model"}}'),
        ConnectionRefusedError("not listening yet"),
    ],
)
def test_preflight_during_loading_is_an_outage(reply: Any) -> None:
    """The message names what was read, so an exit 75 before any request says why."""
    with pytest.raises(TransientError, match=r"^run3: http://127\.0\.0\.1:9/props: "):
        OpenAICompat(RUN3_SPEC, get=FakeGet(reply)).preflight()


def test_a_refused_credential_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("K", KEY)
    refused = (401, {}, json.dumps({"error": {"message": f"invalid key {KEY}"}}).encode())
    with pytest.raises(ConfigurationError, match="HTTP 401") as info:
        OpenAICompat(run3_spec(key_env="K"), get=FakeGet(refused)).preflight()
    assert KEY not in str(info.value)


def test_a_mismatch_names_the_alias_and_the_key() -> None:
    served = ok({**GOOD, "model_alias": "other", "total_slots": 2})
    with pytest.raises(BackendError) as info:
        OpenAICompat(RUN3_SPEC, get=FakeGet(served)).preflight()
    assert info.type is BackendError
    assert str(info.value) == (
        f"run3: the server at http://127.0.0.1:9/props is not {RUN3.model_key}: "
        f"model_alias is 'other', not '{RUN3.model_key}'; total_slots is 2, not 4"
    )


def test_a_mismatch_echoes_server_text_scrubbed_and_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that reflects the bearer token into a field: the refusal names no token, and
    each problem holds at most 300 characters, as every other server text in a message."""
    monkeypatch.setenv("K", KEY)
    served = ok({**GOOD, "model_alias": f"Bearer {KEY} " + "x" * 5000})
    with pytest.raises(BackendError) as info:
        OpenAICompat(run3_spec(key_env="K"), get=FakeGet(served)).preflight()
    head = f"run3: the server at http://127.0.0.1:9/props is not {RUN3.model_key}: "
    assert str(info.value) == head + ("model_alias is 'Bearer [redacted] " + "x" * 5000)[:300]


SLY_KEY = "zz'\"\\-distinctive-7c1"  # a quote of each kind and a backslash


@pytest.mark.parametrize(
    ("field", "served", "shown"),
    [
        ("model_alias", f"Bearer {SLY_KEY}", "'Bearer [redacted]'"),
        ("model_alias", [f"Bearer {SLY_KEY}"], "['Bearer [redacted]']"),
        ("model_alias", {SLY_KEY: 1}, "{'[redacted]': 1}"),
        ("build_info", f"Bearer {SLY_KEY}", "'Bearer [redacted]'"),
        ("build_info", [f"Bearer {SLY_KEY}"], "['Bearer [redacted]']"),
        ("model_path", f"/w/{SLY_KEY}", "'/w/[redacted]'"),
    ],
)
def test_the_refusal_scrubs_the_key_inside_a_repr(
    monkeypatch: pytest.MonkeyPatch, field: str, served: Any, shown: str
) -> None:
    """``repr`` escapes a backslash, and a quote when it matches the delimiter it picks, so a key
    holding them may not be in the quoted text a scrub of the message searches: the key leaves
    the server's value (a string, a list's strings, an object's keys) before the value is
    quoted, at every call site that quotes one: ``model_alias``, a ``build_info`` of the wrong
    shape and ``model_path``. The fourth site, a ``build_info`` of the right shape with the wrong
    commit, cannot echo a key: ``b<digits>-<hex>`` holds no quote, backslash or letter beyond
    ``a-f``, so there is no case to test for it."""
    monkeypatch.setenv("K", SLY_KEY)
    get = FakeGet(ok({**GOOD, field: served}))
    with pytest.raises(BackendError) as info:
        OpenAICompat(run3_spec(key_env="K"), get=get).preflight()
    message = str(info.value)
    assert f"{field} is {shown}, not " in message
    assert "distinctive" not in message


def test_the_token_is_sent_when_one_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """And none when none is set; the wait is the role's own timeout, at most 30 s."""
    monkeypatch.setenv("K", KEY)
    with_key, without = FakeGet(ok(GOOD)), FakeGet(ok(GOOD))
    OpenAICompat(run3_spec(key_env="K", timeout_seconds=5), get=with_key).preflight()
    OpenAICompat(RUN3_SPEC, get=without).preflight()
    assert with_key.calls == [("http://127.0.0.1:9/props", {"authorization": f"Bearer {KEY}"}, 5.0)]
    assert without.calls == [("http://127.0.0.1:9/props", {}, 30.0)]


# ---- the stub ----------------------------------------------------------------------------------


@contextlib.contextmanager
def stub(*args: str, **env: str) -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen(
        [sys.executable, str(STUB), *args],
        env={**os.environ, "STUB_LIFETIME": "60", **env},
        stdout=subprocess.DEVNULL,
    )
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _requests(tmp_path: Path, keys: list[str]) -> Path:
    path = tmp_path / "req.jsonl"
    rows = [{"key": k, "inputs": {"gene": "TBX5", "hit": f"{k}\nA title"}} for k in keys]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.mark.parametrize("alias", ["other", RUN3.model_key])
def test_ask_sends_nothing_to_a_mismatched_server(tmp_path: Path, alias: str) -> None:
    """End to end through ``ask``'s own preflight and the default transports: a server named
    otherwise gets no request and ``ask`` refuses (``AskUsageError``, exit 2 at the command);
    the same server named by the role's key answers every request."""
    port, log = free_port(), tmp_path / "requests.log"
    keys = ["PMID:91000001", "PMID:91000002", "PMID:91000003"]
    answers = tmp_path / "answers.jsonl"
    role = run3_spec(f"http://127.0.0.1:{port}/v1")
    args = ("triage-screen", _requests(tmp_path, keys), answers,
            Site(roles={"triage-screen": role}), REGISTER, RULES_ROOT, None, "schema", None,
            True)  # fmt: skip
    with stub("--host", "127.0.0.1", "--port", str(port), "--alias", alias, "-np", "4",
              "-c", "32768", "-m", WEIGHT, STUB_REQUEST_LOG=str(log)) as proc:  # fmt: skip
        deadline = time.monotonic() + 20
        while not healthy(f"http://127.0.0.1:{port}/health"):
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        if alias == "other":
            refusal = re.escape(f"model_alias is 'other', not '{RUN3.model_key}'")
            with pytest.raises(AskUsageError, match=refusal):
                ask(*args)
            assert not log.exists() and not answers.exists()
        else:
            summary = ask(*args)
            assert (summary.asked, summary.failed) == (3, [])
            assert sorted(log.read_text().splitlines()) == keys


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=10)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(self._path)
        self.sock = sock


def _unix_get(path: str, url: str) -> tuple[int, Any]:
    deadline = time.monotonic() + 20
    while True:
        conn = _UnixConnection(path)
        try:
            conn.request("GET", url)
        except (FileNotFoundError, ConnectionRefusedError):
            conn.close()
            assert time.monotonic() < deadline, "the stub never listened"
            time.sleep(0.05)
            continue
        reply = conn.getresponse()
        result = reply.status, json.loads(reply.read())
        conn.close()
        return result


def test_the_stub_serves_props_on_a_unix_socket() -> None:
    """``/props`` and ``/health`` share the loading polls; then ``/props`` reports the flags."""
    with tempfile.TemporaryDirectory() as short:  # a socket path holds at most 107 bytes
        sock = os.path.join(short, "s.sock")
        with stub("--host", sock, "--alias", "a1", "-np", "2", "-c", "1000", "-m", "/w/m.gguf",
                  STUB_HEALTH_503="2", STUB_BUILD_INFO="b7-abcdef0"):  # fmt: skip
            assert _unix_get(sock, "/health")[0] == 503
            assert _unix_get(sock, "/props")[0] == 503
            assert _unix_get(sock, "/props") == (
                200,
                {
                    "model_alias": "a1",
                    "total_slots": 2,
                    "default_generation_settings": {"n_ctx": 500},
                    "model_path": "/w/m.gguf",
                    "build_info": "b7-abcdef0",
                },
            )
