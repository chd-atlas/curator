"""Any server that speaks ``POST {base_url}/chat/completions`` (vLLM, llama.cpp, a hosted API).

Temperature 0 and seed 0. ``response_format`` is sent only when ``settings.json_schema`` is true
and the request carries a schema. ``settings.max_tokens``, when set, caps the request's own.

For a role whose ``settings.engine.name`` is ``llama.cpp``, ``preflight`` (which ``ask`` runs
before its first request) reads the server's ``/props`` and refuses a server whose ``/props``
does not report what the role's ``model_key`` records (``server_identity``); for any other role it
does nothing.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Final

from chd_curator import server_identity
from chd_curator.backends.base import (
    Answer,
    BackendError,
    Clock,
    Get,
    Post,
    Request,
    call,
    capped,
    fetch_json,
    int_usage,
    now,
    shown,
    timeout_of,
    urllib_get,
    urllib_post,
)
from chd_curator.site import BackendSpec, model_key

PREFLIGHT_TIMEOUT: Final = 30.0


class OpenAICompat:
    def __init__(
        self,
        spec: BackendSpec,
        post: Post = urllib_post,
        clock: Clock = now,
        get: Get = urllib_get,
    ) -> None:
        self.spec = spec
        self._post = post
        self._get = get
        self._clock = clock
        base = spec.settings.get("base_url")
        if not isinstance(base, str) or not base:
            raise BackendError(f"{spec.id}: settings.base_url is required")
        self._base = base
        self._url = base.rstrip("/") + "/chat/completions"
        self._timeout = timeout_of(spec)

    def preflight(self) -> None:
        """For a llama.cpp role, GET the server's ``/props`` and raise ``BackendError`` naming
        every way it differs from what the role's ``model_key`` records; ``fetch_json``'s
        errors pass through (a server still loading answers 503: ``TransientError``, an
        outage)."""
        if not server_identity.is_llama_cpp(self.spec):
            return
        try:
            url = server_identity.props_url(self._base)
        except BackendError as exc:
            raise BackendError(f"{self.spec.id}: {exc}") from None
        secret = self._key()
        headers = {"authorization": f"Bearer {secret}"} if secret else {}
        wait = min(self._timeout, PREFLIGHT_TIMEOUT)
        props = fetch_json(self._get, url, headers, wait, secret, f"{self.spec.id}: {url}")
        problems = server_identity.identity_problems(props, self.spec, secret)
        if problems:
            # a problem may quote a value the server sent, the key already removed from the
            # value; each is scrubbed again as quoted text and capped, one by one
            raise BackendError(
                f"{self.spec.id}: the server at {url} is not {model_key(self.spec)}: "
                + "; ".join(shown(problem, secret) for problem in problems)
            )

    def _key(self) -> str | None:
        name = self.spec.key_env
        if name is None:
            return None
        value = os.environ.get(name, "")
        if not value:
            raise BackendError(f"{self.spec.id}: environment variable {name} is not set")
        return value

    def body(self, req: Request) -> dict[str, Any]:
        limit = capped(self.spec, req.max_tokens)
        body: dict[str, Any] = {
            "model": self.spec.model,
            "messages": [
                {"role": "system", "content": req.system},
                {"role": "user", "content": req.user},
            ],
            "temperature": 0,
            "seed": 0,
            "max_tokens": limit,
        }
        if self.spec.settings.get("json_schema") is True and req.schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "answer", "strict": True, "schema": req.schema},
            }
        return body

    def ask(self, req: Request) -> Answer:
        secret = self._key()
        headers = {"content-type": "application/json"}
        if secret:
            headers["authorization"] = f"Bearer {secret}"
        t0 = self._clock()
        data = call(
            self._post, self._url, headers, self.body(req), self._timeout, secret, self.spec.id
        )
        seconds = self._clock() - t0
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise BackendError(
                f"{self.spec.id}: the reply has no choices[0].message.content"
            ) from None
        if not isinstance(text, str):
            raise BackendError(f"{self.spec.id}: the reply's content is not text")
        meta: Mapping[str, Any] = {
            k: v
            for k, v in (
                ("reasoning_content", choice["message"].get("reasoning_content")),
                ("finish_reason", choice.get("finish_reason")),
            )
            if v is not None
        }
        usage = int_usage(data.get("usage"), ("prompt_tokens", "completion_tokens", "total_tokens"))
        return Answer(req.key, text, usage, seconds, meta)
