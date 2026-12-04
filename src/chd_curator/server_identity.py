"""Is this llama.cpp server running the configuration the role's ``model_key`` records?

``ask`` records every answer under the role's ``model_key`` (kind, model and a hash of the
settings that are not transport), but an ``openai_compat`` request does not carry the settings a
server runs with (slots, context, ``server_args``, weights, engine), so any server at
``base_url`` would answer under that key. For a role whose ``settings.engine.name`` is
``llama.cpp``, ``OpenAICompat.preflight`` reads the server's ``GET /props`` (a llama.cpp
endpoint) before a run's first request, and ``ask`` sends nothing when ``identity_problems``
finds a problem.

What llama-server b12246's ``/props`` reports (read from its source when this check was
designed), and what each field is held to:

- ``model_alias`` (the first ``--alias``) must be the role's ``model_key``: the service names
  its server by the key, so this is the check that it is the server meant.
- ``total_slots`` (``-np``) must be ``settings.slots``;
  ``default_generation_settings.n_ctx`` (``-c`` ÷ ``-np``) must be ``settings.context_per_slot``.
- ``build_info`` is ``b<build number>-<short commit>``. The published image is built from a
  shallow clone, so its build number is probably not the release's (likely ``b1``), and only
  the short commit is checked: it must be 7 to 40 lowercase hex digits and a prefix of
  ``settings.engine.commit``.
- ``model_path`` (``-m``): its file name must end with the first pinned weight file's name
  after its leading ``…`` (a pinned name may start with ``…`` in place of the file name's
  first part, which the register does not record).

Contracts refuse, never default: a field missing or of the wrong type is a problem, and so is
a role setting the check needs and cannot read (it is reported as the role's, not compared
with the server's). The weights' bytes are not checked here: ``chd_curator.service`` checks
them against their pinned sizes and sha256 before it prints the server's flags.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from chd_curator.backends.base import BackendError, scrub
from chd_curator.site import BackendSpec, model_key

_BUILD: Final = re.compile(r"^b\d+-([0-9a-f]{7,40})$", re.ASCII)
_COMMIT: Final = re.compile(r"[0-9a-f]{7,40}")
_ELLIPSIS: Final = "…"


def is_llama_cpp(spec: BackendSpec) -> bool:
    """True when the role records a llama.cpp engine (``settings.engine.name``)."""
    engine = spec.settings.get("engine")
    return isinstance(engine, Mapping) and engine.get("name") == "llama.cpp"


def props_url(base_url: str) -> str:
    """``…/v1`` (one trailing ``/`` allowed) to ``…/props``; any other base is refused."""
    base = base_url.removesuffix("/")
    if not base.endswith("/v1"):
        raise BackendError(
            f"settings.base_url {base_url!r} does not end in /v1, so the server's /props "
            "cannot be found"
        )
    return base.removesuffix("/v1") + "/props"


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 1 else None


def _scrubbed(value: object, secret: str | None) -> object:
    """A JSON value with ``secret`` removed from every string in it (a list's items, an
    object's keys and values)."""
    if isinstance(value, str):
        return scrub(value, secret)
    if isinstance(value, list):
        return [_scrubbed(item, secret) for item in value]
    if isinstance(value, Mapping):
        return {_scrubbed(k, secret): _scrubbed(v, secret) for k, v in value.items()}
    return value


def identity_problems(props: Mapping[str, Any], spec: BackendSpec, secret: str | None) -> list[str]:
    """Each way ``props`` differs from what ``spec`` records, one sentence each; none: a match.

    A server value a sentence quotes has ``secret`` (the role's key) removed before it is
    quoted: ``repr`` always escapes a backslash, and a quote when it matches the delimiter it
    picks, so a key holding one may no longer be found in the quoted text.
    """
    settings = spec.settings
    problems: list[str] = []

    def quoted(served: object) -> str:
        return repr(_scrubbed(served, secret))

    def compare(field: str, served: object, expected: object) -> None:
        if served is None:
            problems.append(f"{field} is missing")
        elif type(served) is not type(expected) or served != expected:
            problems.append(f"{field} is {quoted(served)}, not {expected!r}")

    compare("model_alias", props.get("model_alias"), model_key(spec))

    slots = _count(settings.get("slots"))
    if slots is None:
        problems.append("the role's settings.slots is not an integer of at least 1")
    else:
        compare("total_slots", props.get("total_slots"), slots)

    context = _count(settings.get("context_per_slot"))
    generation = props.get("default_generation_settings")
    if context is None:
        problems.append("the role's settings.context_per_slot is not an integer of at least 1")
    else:
        served = generation.get("n_ctx") if isinstance(generation, Mapping) else None
        compare("default_generation_settings.n_ctx", served, context)

    engine = settings.get("engine")
    commit = engine.get("commit") if isinstance(engine, Mapping) else None
    build = props.get("build_info")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        problems.append("the role's settings.engine.commit is not a git commit")
    elif build is None:
        problems.append("build_info is missing")
    else:
        found = _BUILD.fullmatch(build) if isinstance(build, str) else None
        if found is None:
            problems.append(f"build_info is {quoted(build)}, not b<build>-<commit>")
        elif not commit.startswith(found.group(1)):
            problems.append(f"build_info is {quoted(build)}, not commit {commit}")

    weights = settings.get("weights")
    files = weights.get("files") if isinstance(weights, Mapping) else None
    first = files[0] if isinstance(files, list) and files else None
    name = first.get("name") if isinstance(first, Mapping) else None
    tail = name.removeprefix(_ELLIPSIS) if isinstance(name, str) else ""
    path = props.get("model_path")
    if not tail:
        problems.append("the role's settings.weights.files names no first weight file")
    elif path is None:
        problems.append("model_path is missing")
    elif not isinstance(path, str) or not path.rsplit("/", 1)[-1].endswith(tail):
        problems.append(f"model_path is {quoted(path)}, not the pinned weight file {name!r}")
    return problems
