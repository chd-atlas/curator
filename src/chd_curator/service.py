"""The flags of the shared llama-server, derived from one register entry, and a weights check.

A launcher runs ``python -m chd_curator.service flags ROLE REF WEIGHTS_DIR SOCKET [REGISTER]``
inside the container and starts llama-server with the words it prints (NUL-separated). The
decision behind it: the server runs exactly what the entry's ``model_key`` records (threads,
slots, context, ``server_args``), never a value taken from the machine, and it first checks the
weights against the entry's pinned sizes and sha256, because a different file under the same
name would run a different model under the qualified key. Contracts refuse, never default.

The entry's flags are checked before the weights are read (minutes for run 3's), so a
configuration error is reported at once. The command exits 2 on a refusal, and 3 when the
weights folder or a weight file cannot be read (a share not mounted yet, an I/O error), which
may pass: the launcher retries that one and never a mismatch.

The server listens only on a Unix socket, with no web UI, no ``/slots`` and no ``--api-key``.
The ``--load-mode none`` and ``--reasoning on|off`` rules are ``serve-and-ask.sh``'s, with one
difference: here each must be two words. b12246 looks each word up whole, so it refuses
``--load-mode=none`` at start, which ``serve-and-ask.sh`` still accepts.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Any, Final

from chd_curator.jobs import server_args_words
from chd_curator.register import Entry, RegisterError, find_entry, load_register
from chd_curator.site import SiteError

# Flags the service sets itself or keeps off: an entry may not carry them. Every spelling in
# llama.cpp b12246's option table (common/arg.cpp); its parser also reads `_` as `-` in a word
# that starts with `--` (`--api_key`), which _flag_of does too.
_OWNED: Final = frozenset(
    [
        "-m",
        "--model",
        "-t",
        "--threads",
        "-c",
        "--ctx-size",
        "-np",
        "--parallel",
        "--host",
        "--port",
        "-a",
        "--alias",
        "--api-key",
        "--api-key-file",
        "--slots",
        "--no-slots",
        "--webui",
        "--ui",
        "--no-webui",
        "--no-ui",
        "--props",
        "-hf",
        "-hfr",
        "--hf-repo",
        "-hff",
        "--hf-file",
        "-mu",
        "--model-url",
        "-dr",
        "--docker-repo",
        "--slot-save-path",
    ]
)
# Flags that could send request text to a log (--log-prompts-dir writes every prompt to a file).
_VERBOSE: Final = frozenset(
    [
        "-v",
        "--verbose",
        "--log-verbose",
        "-lv",
        "--verbosity",
        "--log-verbosity",
        "--log-file",
        "--log-prompts-dir",
    ]
)
_SOCKET_MAX_BYTES: Final = 107
_CHUNK: Final = 16 * 1024 * 1024
_ELLIPSIS: Final = "…"


class ServiceError(Exception):
    """An entry or a weights directory the service cannot run truthfully."""


class WeightsUnreadable(ServiceError):
    """The weights folder or a weight file could not be read (an ``OSError``): not a mismatch."""


def _setting(entry: Entry, key: str) -> int:
    value = entry.backend.get("settings", {}).get(key)
    if type(value) is not int or value < 1:
        raise ServiceError(f"entry {entry.name!r}: settings.{key} must be an integer of at least 1")
    return value


def _flag_of(word: str) -> str:
    """``word`` as b12246 looks it up: ``_`` read as ``-`` when it starts with ``--``."""
    return word.replace("_", "-") if word.startswith("--") else word


def weight_files(entry: Entry, weights_dir: Path) -> list[Path]:
    """The files of ``weights_dir`` for each pinned weight file of ``entry``, in pinned order.

    A pinned name may start with one ``…`` (the repository's prefix is not recorded); it is
    matched by the text after it, as a suffix. Not exactly one match is refused.
    """
    pinned = entry.backend.get("settings", {}).get("weights", {}).get("files")
    if not isinstance(pinned, list) or not pinned:
        raise ServiceError(f"entry {entry.name!r} pins no weight files")
    try:
        present = sorted(p for p in weights_dir.iterdir() if p.is_file())
    except OSError as exc:
        raise WeightsUnreadable(f"cannot read the weights directory {weights_dir}: {exc}") from None
    found: list[Path] = []
    for item in pinned:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.removeprefix(_ELLIPSIS):
            raise ServiceError(f"entry {entry.name!r} has a weight file without a name")
        tail = name.removeprefix(_ELLIPSIS)
        matches = [p for p in present if p.name.endswith(tail)]
        if len(matches) != 1:
            raise ServiceError(
                f"{len(matches)} files in {weights_dir} match the pinned weight file {name!r}"
                + (f": {', '.join(p.name for p in matches)}" if matches else "")
            )
        found.append(matches[0])
    return found


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def verify_weights(entry: Entry, weights_dir: Path) -> Path:
    """Check each pinned file's size, then its sha256; the first file's path (for ``-m``)."""
    files = weight_files(entry, weights_dir)
    pinned: list[Any] = entry.backend["settings"]["weights"]["files"]
    for path, item in zip(files, pinned, strict=True):
        size, sha = item.get("bytes"), item.get("sha256")
        if type(size) is not int or not isinstance(sha, str) or not sha:
            raise ServiceError(f"entry {entry.name!r}: {path.name} has no pinned bytes and sha256")
        try:
            actual = path.stat().st_size
            if actual != size:
                raise ServiceError(f"{path.name} is {actual} bytes; the entry pins {size}")
            if _sha256(path) != sha:
                raise ServiceError(f"{path.name} does not match its pinned sha256")
        except OSError as exc:
            raise WeightsUnreadable(f"cannot read {path}: {exc}") from None
    return files[0]


def _has_pair(words: list[str], flag: str, values: tuple[str, ...]) -> bool:
    return any(
        word == flag and i + 1 < len(words) and words[i + 1] in values
        for i, word in enumerate(words)
    )


def service_flags(entry: Entry, model: Path, socket: Path) -> list[str]:
    """llama-server's flags for ``entry``, listening on the Unix socket ``socket``."""
    slots = _setting(entry, "slots")
    context = _setting(entry, "context_per_slot")
    cores = _setting(entry, "cores")
    try:
        words = server_args_words(
            entry.backend["settings"].get("server_args"), f"entry {entry.name!r} server_args"
        )
    except SiteError as exc:
        raise ServiceError(str(exc)) from None
    for word in words:
        # b12246 looks each word up whole, so `--load-mode=none` is an unknown option to it.
        if word.startswith("-") and "=" in word:
            raise ServiceError(
                f"entry {entry.name!r}: server_args holds {word!r}; llama.cpp takes an option's "
                "value as the next word, never after '='"
            )
    if not _has_pair(words, "--load-mode", ("none",)):
        raise ServiceError(f"entry {entry.name!r}: server_args must hold '--load-mode none'")
    if not _has_pair(words, "--reasoning", ("on", "off")):
        raise ServiceError(
            f"entry {entry.name!r}: server_args must state '--reasoning on' or '--reasoning off', "
            "never auto"
        )
    for word in words:
        flag = _flag_of(word)
        held = word if flag == word else f"{word} (llama.cpp reads {flag})"
        if flag in _OWNED:
            raise ServiceError(
                f"entry {entry.name!r}: server_args holds {held}, which only the service sets"
            )
        if flag in _VERBOSE:
            raise ServiceError(
                f"entry {entry.name!r}: server_args holds {held}; no request text may reach a log"
            )
    sock = str(socket)
    if not sock.endswith(".sock"):
        raise ServiceError(f"the socket path {sock!r} must end in .sock")
    if len(os.fsencode(sock)) > _SOCKET_MAX_BYTES:
        raise ServiceError(f"the socket path is over {_SOCKET_MAX_BYTES} bytes")
    return [
        "-m", str(model),
        "-np", str(slots),
        "-c", str(slots * context),
        "-t", str(cores),
        *words,
        "--host", sock,
        "--alias", entry.model_key,
        "--no-webui",
        "--no-slots",
    ]  # fmt: skip


def main(argv: list[str]) -> int:
    match argv:
        case ["flags", role, ref, weights_dir, socket, *rest] if len(rest) <= 1:
            try:
                register = load_register(Path(rest[0]) if rest else None)
                entry = find_entry(role, ref, register)
                service_flags(entry, Path(weights_dir), Path(socket))  # refuse before reading
                model = verify_weights(entry, Path(weights_dir))
                flags = service_flags(entry, model, Path(socket))
            except WeightsUnreadable as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 3
            except (ServiceError, SiteError, RegisterError) as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            sys.stdout.write("\0".join(flags))
            return 0
        case _:
            print(
                "usage: python -m chd_curator.service flags ROLE REF WEIGHTS_DIR SOCKET [REGISTER]",
                file=sys.stderr,
            )
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
