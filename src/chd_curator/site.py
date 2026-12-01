"""The site config: which backend fills each model role at this site.

A site (a laptop, a cluster) keeps one YAML outside every repository::

    roles:
      <role>:
        id: <label>              kind: openai_compat | anthropic | claude_code | replay | fake
        model: <model id>        settings: {...}       (optional)
        context_tokens: <int>    concurrency: <int>    key_env: <ENV VAR NAME>  (optional)
      <role>:
        use: <register entry name or model_key>   id, context_tokens, concurrency, key_env and
                                                  settings (transport keys only) are optional
    reviewer: <name>   atlas: <path>   results: <path>
    cluster: {host, folder, partition, memory, max_hours, llama_server, model_file, modules}

A ``use:`` role takes kind, model and every non-transport setting from the register entry it
names, so its ``model_key`` is the entry's by construction (and is checked). ``reviewer``,
``atlas``, ``results`` and ``cluster`` are optional top-level sections.

The file should never hold a secret. Keys arrive in the environment (a Nextflow secret becomes
an environment variable), and ``key_env`` names the variable. The guards below refuse the common
shapes of a pasted secret: an unknown key (so ``api_key:`` has nowhere to go); any non-empty value,
of any type, under a key whose name says it is a secret (key, token, secret, password, auth,
bearer, pass, credential, cookie), at any depth of ``settings``; a string that starts ``sk-`` or
``Bearer ``; and a URL carrying ``user:pw@`` userinfo, even under a transport key. ``key_env``
must look like a variable name, so a pasted key does not pass as one. These guards cannot prove a
file holds no secret, which is why the site file stays outside every repository.

``model_key`` is what the register is keyed on: kind and model, plus a hash of every setting that
is not transport: the recorded identity of the configuration, not a statement of what the
backend sends (the HTTP backends send temperature 0 whatever the settings say, and
``openai_compat`` seed 0; ``server_args`` is what ``serve-and-ask.sh`` runs). Transport
settings (where the server is, how long to wait) are left out.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, cast

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from chd_curator.roles import ROLES

KINDS: Final = ("openai_compat", "anthropic", "claude_code", "replay", "fake")
TRANSPORT_KEYS: Final = frozenset({"base_url", "timeout_seconds", "dir"})
FAMILIES: Final = ("fable", "opus", "sonnet", "haiku")

_BACKEND_KEYS: Final = frozenset(
    {"id", "kind", "model", "settings", "context_tokens", "concurrency", "key_env"}
)
_USE_KEYS: Final = frozenset({"use", "id", "context_tokens", "concurrency", "key_env", "settings"})
_TOP_KEYS: Final = frozenset({"roles", "reviewer", "atlas", "results", "cluster"})
_CLUSTER_KEYS: Final = frozenset(
    {
        "host",
        "folder",
        "partition",
        "memory",
        "max_hours",
        "llama_server",
        "model_file",
        "modules",
    }
)
_CLUSTER_REQUIRED: Final = _CLUSTER_KEYS - {"modules"}
_MEMORY: Final = re.compile(r"[1-9][0-9]*[KMGT]?")
# Cluster values reach ssh and a remote shell: an allowlist, never a denylist.
_HOST: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]*")
_CLUSTER_PATH: Final = re.compile(r"(/|~/|\$WORK/)[A-Za-z0-9/._+@~%-]+")
_MODULE: Final = re.compile(r"[A-Za-z0-9_./+][A-Za-z0-9_./+-]*")
_SECRET_NAME: Final = re.compile(
    r"key|token|secret|password|auth|bearer|pass|credential|cookie", re.I
)
# Names that match the pattern above and are not secrets: the variable's name, and token counts.
# Each must be a plain integer (or, for key_env, a string), which _backend and _scan check.
_COUNT_NAMES: Final = frozenset(
    {"context_tokens", "max_tokens", "max_output_tokens", "max_completion_tokens"}
)
_USERINFO: Final = re.compile(r"^[a-z][a-z0-9+.-]*://[^/?#]*@", re.I)
_ENV_NAME: Final = re.compile(r"[A-Z_][A-Z0-9_]*")

Kind = Literal["openai_compat", "anthropic", "claude_code", "replay", "fake"]


class SiteError(Exception):
    """The site config is unreadable, malformed, or holds something it must not."""


@dataclass(frozen=True)
class BackendSpec:
    id: str
    kind: Kind
    model: str
    settings: Mapping[str, Any]
    context_tokens: int
    concurrency: int
    key_env: str | None


@dataclass(frozen=True)
class ClusterSpec:
    """Where the screen's job runs (the pipeline submits it). The paths stay strings; ``$WORK``
    and ``~/`` are resolved against the cluster account's values."""

    host: str
    folder: str
    partition: str
    memory: str
    max_hours: float
    llama_server: str
    model_file: str
    modules: tuple[str, ...] = ()


@dataclass(frozen=True)
class Site:
    roles: Mapping[str, BackendSpec]
    reviewer: str | None = None
    atlas: Path | None = None
    results: Path | None = None
    cluster: ClusterSpec | None = None


def default_site_path() -> Path | None:
    """``$CHD_CURATOR_SITE`` when set (an empty value means no site), else the user's config."""
    env = os.environ.get("CHD_CURATOR_SITE")
    if env is not None:
        return Path(env) if env else None
    return Path("~/.config/chd-curator/site.yaml").expanduser()


def canonical_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def model_key(b: BackendSpec) -> str:
    """``kind:model``, plus ``@`` and 12 hex digits of the settings that are not transport."""
    key = f"{b.kind}:{b.model}"
    own = {k: v for k, v in b.settings.items() if k not in TRANSPORT_KEYS}
    if not own:
        return key
    try:
        text = canonical_json(own)
    except (TypeError, ValueError) as exc:
        raise SiteError(f"settings of {b.id!r} are not plain data: {exc}") from None
    return f"{key}@{hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]}"


def _scan_for_secrets(node: object, where: str) -> None:
    if isinstance(node, str):
        if node.startswith("sk-") or node.lower().startswith("bearer "):
            raise SiteError(f"{where}: a value that looks like a key; keep keys in the environment")
        if _USERINFO.match(node):
            raise SiteError(f"{where}: a URL with credentials in it; keep keys in the environment")
    elif isinstance(node, Mapping):
        for name, value in node.items():
            here = f"{where}.{name}"
            if name == "key_env":
                continue
            if name in _COUNT_NAMES:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise SiteError(f"{here} must be an integer")
                continue
            if _SECRET_NAME.search(str(name)) and value not in (None, "", [], {}):
                raise SiteError(f"{here}: a secret has no place in the site config; use key_env")
            _scan_for_secrets(value, here)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _scan_for_secrets(value, f"{where}[{i}]")


def _int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise SiteError(f"{where} must be an integer of at least 1")
    return value


def _use_backend(role: str, raw: Mapping[str, Any], register: list[Any]) -> BackendSpec:
    from chd_curator.register import RegisterError, find_entry

    where = f"roles.{role}"
    unknown = sorted(set(map(str, raw)) - _USE_KEYS)
    if unknown:
        raise SiteError(
            f"{where}: a role with use: takes only {', '.join(sorted(_USE_KEYS))}; "
            f"unknown or identity key(s) {', '.join(unknown)} are refused"
        )
    _scan_for_secrets(raw, where)
    ref = raw["use"]
    if not isinstance(ref, str) or not ref.strip():
        raise SiteError(f"{where}.use must be a register entry name or model_key")
    try:
        entry = find_entry(role, ref, register)
    except RegisterError as exc:
        raise SiteError(f"{where}.use: {exc}") from None
    base = entry.backend
    for need in ("kind", "model"):
        if not isinstance(base.get(need), str):
            raise SiteError(f"{where}.use: register entry {entry.name!r} records no {need}")
    own = raw.get("settings") or {}
    if not isinstance(own, Mapping):
        raise SiteError(f"{where}.settings must be a mapping")
    stray = sorted(str(k) for k in own if k not in TRANSPORT_KEYS)
    if stray:
        raise SiteError(
            f"{where}.settings: with use:, only transport settings "
            f"({', '.join(sorted(TRANSPORT_KEYS))}) may be given, not {', '.join(stray)}"
        )
    merged: dict[str, Any] = {
        "id": raw.get("id", entry.name),
        "kind": base["kind"],
        "model": base["model"],
        "settings": {**(base.get("settings") or {}), **own},
    }
    for count in ("context_tokens", "concurrency"):
        value = raw.get(count, base.get(count))
        if value is None:
            raise SiteError(
                f"{where}: {count} is required (neither the site nor register entry "
                f"{entry.name!r} gives it)"
            )
        merged[count] = value
    if "key_env" in raw:
        merged["key_env"] = raw["key_env"]
    spec = _backend(role, merged)
    if model_key(spec) != entry.model_key:
        raise SiteError(
            f"{where}: use {entry.name!r} resolves to {model_key(spec)}, not the register's "
            f"{entry.model_key}"
        )
    return spec


def _backend(role: str, raw: object) -> BackendSpec:
    where = f"roles.{role}"
    if not isinstance(raw, Mapping):
        raise SiteError(f"{where} must be a mapping")
    unknown = sorted(set(map(str, raw)) - _BACKEND_KEYS)
    if unknown:
        raise SiteError(f"{where}: unknown key(s) {', '.join(unknown)}")
    _scan_for_secrets(raw, where)
    for need in ("id", "kind", "model", "context_tokens", "concurrency"):
        if need not in raw:
            raise SiteError(f"{where}: {need} is required")
    for text in ("id", "model"):
        if not isinstance(raw[text], str) or not raw[text].strip():
            raise SiteError(f"{where}.{text} must be a non-empty string")
    if raw["kind"] not in KINDS:
        raise SiteError(f"{where}.kind {raw['kind']!r} is not one of {', '.join(KINDS)}")
    settings = raw.get("settings") or {}
    if not isinstance(settings, Mapping):
        raise SiteError(f"{where}.settings must be a mapping")
    key_env = raw.get("key_env")
    if key_env is not None and not (isinstance(key_env, str) and _ENV_NAME.fullmatch(key_env)):
        raise SiteError(f"{where}.key_env must be the NAME of an environment variable")
    spec = BackendSpec(
        id=raw["id"],
        kind=cast(Kind, raw["kind"]),
        model=raw["model"],
        settings=dict(settings),
        context_tokens=_int(raw["context_tokens"], f"{where}.context_tokens"),
        concurrency=_int(raw["concurrency"], f"{where}.concurrency"),
        key_env=key_env,
    )
    model_key(spec)  # settings must serialise
    return spec


def _family(model: str) -> str | None:
    lower = model.lower()
    found = [(lower.index(w), w) for w in FAMILIES if w in lower]
    return min(found)[1] if found else None


def same_model(a: str, b: str) -> bool:
    """Equal ignoring case, or the same Claude family word in both."""
    if a.lower() == b.lower():
        return True
    fa = _family(a)
    return fa is not None and fa == _family(b)


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise SiteError(f"{where} must be a non-empty string without surrounding space")
    _scan_for_secrets(value, where)
    return value


def _reviewer(value: object) -> str:
    return _text(value, "reviewer")


def _local_path(value: object, where: str) -> Path:
    text = _text(value, where)
    if not (text.startswith("/") or text.startswith("~/")):
        raise SiteError(f"{where} must be an absolute path or start with ~/")
    return Path(text).expanduser()


def _cluster_path(value: object, where: str) -> str:
    text = _text(value, where)
    if not _CLUSTER_PATH.fullmatch(text):
        raise SiteError(
            f"{where} must start with /, ~/ or $WORK/ and then hold only letters, digits and "
            f"/ . _ - + @ ~ %: {text!r}"
        )
    return text


def _partition(value: object) -> str:
    text = _text(value, "cluster.partition")
    if any(c.isspace() for c in text):  # a job script passes it as --partition=<value>
        raise SiteError(f"cluster.partition must not hold whitespace: {text!r}")
    return text


def _cluster(raw: object) -> ClusterSpec:
    if not isinstance(raw, Mapping):
        raise SiteError("cluster must be a mapping")
    unknown = sorted(set(map(str, raw)) - _CLUSTER_KEYS)
    if unknown:
        raise SiteError(f"cluster: unknown key(s) {', '.join(unknown)}")
    for need in sorted(_CLUSTER_REQUIRED):
        if need not in raw:
            raise SiteError(f"cluster.{need} is required")
    host = _text(raw["host"], "cluster.host")
    if not _HOST.fullmatch(host):  # ssh would read a leading '-' as an option
        raise SiteError(
            "cluster.host must be a host name or ssh alias: letters, digits, '.', '_', '@' and "
            f"'-', starting with a letter or digit: {host!r}"
        )
    memory = _text(raw["memory"], "cluster.memory")
    if not _MEMORY.fullmatch(memory):
        raise SiteError(
            f"cluster.memory must look like 200G (digits, optionally followed by K, M, G or T): "
            f"{memory!r}"
        )
    hours = raw["max_hours"]
    if isinstance(hours, bool) or not isinstance(hours, int | float) or not 0 < hours < 1e6:
        raise SiteError("cluster.max_hours must be a number greater than 0")
    modules = raw.get("modules") or []
    if not isinstance(modules, list):
        raise SiteError("cluster.modules must be a list of module names")
    names = tuple(_text(m, f"cluster.modules[{i}]") for i, m in enumerate(modules))
    for m in names:
        if not _MODULE.fullmatch(m):
            raise SiteError(
                f"cluster.modules: {m!r} is not a module name (no space or comma; no leading -)"
            )
    return ClusterSpec(
        host=host,
        folder=_cluster_path(raw["folder"], "cluster.folder"),
        partition=_partition(raw["partition"]),
        memory=memory,
        max_hours=float(hours),
        llama_server=_cluster_path(raw["llama_server"], "cluster.llama_server"),
        model_file=_cluster_path(raw["model_file"], "cluster.model_file"),
        modules=names,
    )


def load_site(path: Path) -> Site:
    try:
        data = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    except (OSError, YAMLError, UnicodeDecodeError) as exc:
        raise SiteError(f"cannot read site config {path}: {exc}") from None
    if not isinstance(data, Mapping) or "roles" not in data:
        raise SiteError("a site config is a mapping with a roles key")
    extra = sorted(set(map(str, data)) - _TOP_KEYS)
    if extra:
        raise SiteError(
            f"unknown top-level key(s) {', '.join(extra)} (one of {', '.join(sorted(_TOP_KEYS))})"
        )
    roles = data["roles"]
    if not isinstance(roles, Mapping) or not roles:
        raise SiteError("roles must map role names to backends")
    out: dict[str, BackendSpec] = {}
    register: list[Any] | None = None
    for name, raw in roles.items():
        if name not in ROLES:
            raise SiteError(f"roles.{name}: not a role (one of {', '.join(ROLES)})")
        if isinstance(raw, Mapping) and "use" in raw:
            if register is None:
                from chd_curator.register import RegisterError, load_register

                try:
                    register = load_register()
                except RegisterError as exc:
                    raise SiteError(f"roles.{name}.use: {exc}") from None
            out[name] = _use_backend(name, raw, register)
        else:
            out[name] = _backend(name, raw)
    if (
        "extract" in out
        and "blind-read" in out
        and same_model(out["extract"].model, out["blind-read"].model)
    ):
        raise SiteError(
            "extract and blind-read must be different models: "
            f"{out['extract'].model!r} and {out['blind-read'].model!r} are the same model"
        )
    return Site(
        roles=out,
        reviewer=_reviewer(data.get("reviewer")) if "reviewer" in data else None,
        atlas=_local_path(data["atlas"], "atlas") if "atlas" in data else None,
        results=_local_path(data["results"], "results") if "results" in data else None,
        cluster=_cluster(data["cluster"]) if "cluster" in data else None,
    )
