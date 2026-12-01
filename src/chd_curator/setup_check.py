"""Check a whole setup in one pass: the site file, the roles, ``claude``, the atlas, the results
folder and, when the site names a cluster, the cluster.

``run_checks`` returns one :class:`Finding` per check, in a fixed order, and never raises for a
bad setup: a bad setup is what it reports. It never submits a job. The only thing it can run on
the cluster besides read-only probes is the install command of a failing ``cluster-curator`` check,
and the caller does that only after the user says yes.

Cluster commands go through ``ssh -o BatchMode=yes -o ConnectTimeout=20 -- <host> <command>``,
one ssh per check at most, so ``sinfo`` is asked of the cluster and never of this machine. A probe
that ssh itself fails (exit 255, or 124 when it does not answer in time) is reported as an ssh
failure, never as a missing file. A one-line detail quoting remote output keeps its last
non-empty line, which is where ssh puts the reason after any warnings.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from chd_curator.register import RegisterError, find_entry, load_register
from chd_curator.register import allowed as allowed
from chd_curator.roles import ROLES
from chd_curator.site import ClusterSpec, Site, SiteError, load_site, model_key

DISTRIBUTION: Final = "chd-curator"
REPOSITORY: Final = "https://github.com/chd-atlas/curator"
SSH_OPTIONS: Final = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=20")
SSH_SECONDS: Final = 120
INSTALL_SECONDS: Final = 1800  # the --fix install, which the user is watching
_SSH_FAILED: Final = (124, 255)  # 124: _ssh's own timeout; 255: ssh could not run the command
# Run on the cluster by the venv's own interpreter: its version and the commit it was built from.
_IDENTITY_CODE: Final = (
    "import importlib.metadata as m, json\n"
    f"d = m.distribution({DISTRIBUTION!r})\n"
    "t = d.read_text('direct_url.json')\n"
    "c = (json.loads(t).get('vcs_info') or {}).get('commit_id') if t else None\n"
    "print(d.version, c or '')\n"
)


@dataclass(frozen=True)
class Finding:
    """One check's result; ``command`` is a remote command that would fix it, when there is one."""

    name: str
    ok: bool
    detail: str
    fix: str = ""
    command: str | None = None

    def __post_init__(self) -> None:
        if not self.ok and not self.fix:
            raise ValueError(f"check {self.name!r} failed with no fix to show")


def running_curator() -> tuple[str, str | None]:
    """The running curator's version and the commit it was installed from (``None`` if not VCS)."""
    dist = importlib.metadata.distribution(DISTRIBUTION)
    commit: str | None = None
    text = dist.read_text("direct_url.json")
    if text:
        try:
            info = json.loads(text).get("vcs_info") or {}
        except (ValueError, AttributeError):
            info = {}
        value = info.get("commit_id") if isinstance(info, dict) else None
        commit = value if isinstance(value, str) and value else None
    return dist.version, commit


def curator_venv(folder: str, commit: str | None, version: str) -> str:
    return f"{folder}/curator-{commit[:12] if commit else 'v' + version}"


def install_command(
    spec: ClusterSpec, commit: str | None, *, version: str = "", folder: str | None = None
) -> str:
    """The command that builds the cluster's curator venv from this curator's commit (or tag).

    ``--clear`` replaces a venv folder an earlier, unfinished install left behind (uv refuses an
    existing folder without it). The paths are quoted: ``folder`` holds ``$WORK`` as the cluster
    expanded it, which this side does not control."""
    venv = curator_venv(folder if folder is not None else spec.folder, commit, version)
    ref = commit if commit else f"v{version}"
    return (
        f"uv venv --clear --python 3.12 {shlex.quote(venv)} && "
        f"uv pip install --python {shlex.quote(venv + '/bin/python')} "
        f'"git+{REPOSITORY}@{ref}"'
    )


def parse_time_limit(text: str) -> float | None:
    """Hours in a Slurm limit (``D-HH:MM:SS``, ``HH:MM:SS``, ``MM:SS``, ``infinite`` or
    ``unlimited``), else None."""
    t = text.strip()
    if t.lower() in ("infinite", "unlimited"):
        return float("inf")
    days = 0
    if "-" in t:
        d, _, t = t.partition("-")
        if not d.isdigit():
            return None
        days = int(d)
    parts = t.split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    seconds = nums[-1] + 60 * nums[-2] + (3600 * nums[-3] if len(nums) == 3 else 0)
    return days * 24 + seconds / 3600


def _ssh(
    host: str, command: str, *, seconds: int = SSH_SECONDS, late: str | None = None
) -> tuple[int, str]:
    """``command``'s exit code and output on ``host``; ``--`` ends ssh's options before it."""
    try:
        done = subprocess.run(
            ["ssh", *SSH_OPTIONS, "--", host, command],
            capture_output=True,
            text=True,
            timeout=seconds,
            check=False,
        )
    except FileNotFoundError:
        return 127, "ssh is not installed here"
    except subprocess.TimeoutExpired:
        return 124, late or f"no answer from {host} in {seconds} s"
    return done.returncode, (done.stdout if done.returncode == 0 else done.stdout + done.stderr)


def run_remote(host: str, command: str) -> tuple[int, str]:
    """Run ``command`` on ``host`` through ssh (the ``--fix`` step); its exit code and output.

    It waits ``INSTALL_SECONDS``, not a probe's ``SSH_SECONDS``: the host has answered every
    probe by then, so running out of time means the install did not finish."""
    return _ssh(
        host,
        command,
        seconds=INSTALL_SECONDS,
        late=(
            f"the install did not finish in {INSTALL_SECONDS} s; check again, and --fix "
            "replaces a half-built venv"
        ),
    )


def _last_line(text: str) -> str:
    """The last non-empty line of ``text``: ssh's reason follows its warnings."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else "no output"


def _ssh_problem(name: str, host: str, out: str) -> Finding:
    """A probe that ssh could not run: the ssh line passed, so this is transient or ssh's own."""
    return _problem(
        name,
        f"ssh to {host} failed: {_last_line(out)}",
        f"check again; if it repeats, check that ssh {host} runs a command without a prompt",
    )


def _problem(name: str, detail: str, fix: str, command: str | None = None) -> Finding:
    return Finding(name, False, detail, fix, command)


def _site_checks(site: Site, shadow_roles: Sequence[str]) -> list[Finding]:
    out: list[Finding] = []
    if site.reviewer:
        out.append(Finding("site", True, f"loaded; reviewer {site.reviewer}"))
    else:
        out.append(
            _problem("site", "no reviewer in the site file", "add reviewer to the site file")
        )
    try:
        register = load_register()
    except RegisterError as exc:
        out.append(
            _problem(
                "roles",
                f"curator's register does not load: {exc}",
                "reinstall chd-curator; its packaged register is damaged",
            )
        )
        return out
    parts: list[str] = []
    bad: list[str] = []
    for role, spec in site.roles.items():
        key = model_key(spec)
        if allowed(role, spec, register) is not None:
            parts.append(f"{role}={key}")
        elif role in shadow_roles:
            parts.append(f"{role}={key} (runs in shadow)")
        else:
            parts.append(f"{role}={key}")
            bad.append(role)
    missing = [r for r in ROLES if r not in site.roles]
    if bad or missing:
        notes = [f"not qualified: {', '.join(bad)}"] if bad else []
        fixes = (
            [
                "use a register entry whose verdict is pass or reference for "
                + ", ".join(bad)
                + " (use: <entry name>)"
            ]
            if bad
            else []
        )
        for role in missing:
            notes.append(f"{role} is not defined")
            names = ", ".join(e.name for e in register if e.role == role) or "none registered"
            fixes.append(f"add roles.{role} to the site file (use: one of {names})")
        out.append(_problem("roles", "; ".join([*parts, *notes]), "; ".join(fixes)))
    else:
        out.append(Finding("roles", True, "; ".join(parts)))
    return out


def _check_claude(site: Site) -> Finding:
    needed = any(s.kind == "claude_code" for s in site.roles.values())
    try:
        done = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=10, check=False
        )
        ok = done.returncode == 0
        detail = (done.stdout.strip() or done.stderr.strip()).splitlines()
        text = detail[0] if detail else f"exit {done.returncode}"
    except FileNotFoundError:
        ok, text = False, "claude is not on PATH"
    except OSError as exc:
        ok, text = False, f"claude cannot run: {exc.strerror or exc}"
    except subprocess.TimeoutExpired:
        ok, text = False, "claude --version did not answer in 10 s"
    if ok:
        return Finding("claude", True, text)
    if not needed:
        return Finding("claude", True, f"{text}; no role uses claude_code")
    return _problem(
        "claude", text, "install Claude Code and sign in once (run claude), then check again"
    )


def _check_atlas(site: Site) -> Finding:
    if site.atlas is None:
        return _problem("atlas", "no atlas in the site file", "add atlas to the site file")
    atlas = site.atlas
    if not os.path.isdir(atlas):
        return _problem(
            "atlas",
            f"no atlas checkout at {atlas}",
            "correct atlas in the site file, or clone the atlas there",
        )
    cli = atlas / ".venv" / "bin" / "chd-atlas"
    env = {**os.environ, "PYTHONPATH": str(atlas / "src")}
    try:
        done = subprocess.run(
            [str(cli), "--help"], capture_output=True, text=True, env=env, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _problem(
            "atlas",
            f"cannot run {cli}: {exc}",
            f"create the atlas venv ({atlas}/.venv) and install it there",
        )
    if done.returncode != 0:
        return _problem(
            "atlas",
            f"{cli} --help exited {done.returncode}",
            f"reinstall the atlas into {atlas}/.venv",
        )
    detail = "chd-atlas runs"
    if not os.path.exists(atlas / ".git"):
        return Finding("atlas", True, f"{detail}; not a git checkout")
    try:
        count = subprocess.run(
            ["git", "-C", str(atlas), "rev-list", "--count", "HEAD..origin/dev"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        count = None
    if count is None or count.returncode != 0:
        detail += "; origin/dev not fetched"
    elif count.stdout.strip() not in ("", "0"):
        n = count.stdout.strip()
        commits = "commit" if n == "1" else "commits"
        detail += f"; {n} {commits} behind origin/dev as last fetched; git pull"
    return Finding("atlas", True, detail)


def _check_results(site: Site) -> Finding:
    if site.results is None:
        return _problem("results", "no results in the site file", "add results to the site file")
    path = site.results
    try:
        if path.exists() and not path.is_dir():
            return _problem("results", f"{path} is not a folder", "point results at a folder")
        return _results_location(site, path)
    except OSError as exc:
        return _problem(
            "results",
            f"cannot look at {path}: {exc.strerror or exc}",
            "choose a results folder you can reach, or fix the permissions above it",
        )


def _results_location(site: Site, path: Path) -> Finding:
    if site.atlas is not None:
        real, atlas = Path(os.path.realpath(path)), Path(os.path.realpath(site.atlas))
        if real == atlas or atlas in real.parents:
            return _problem(
                "results",
                f"{path} is inside the atlas checkout",
                "point results at a folder outside the atlas",
            )
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if os.access(probe, os.W_OK | os.X_OK):
        return Finding(
            "results", True, f"{path} is writable" if probe == path else f"{path} can be created"
        )
    return _problem("results", f"{probe} is not writable", f"make {probe} writable by you")


@dataclass(frozen=True)
class _Paths:
    folder: str | None
    llama: str | None
    model: str | None


def _expand(path: str, work: str, home: str) -> str | None:
    if path.startswith("$WORK/"):
        return f"{work}/{path[6:]}" if work else None
    if path.startswith("~/"):
        return f"{home}/{path[2:]}" if home else None
    return path


def _cluster_paths(spec: ClusterSpec) -> tuple[Finding, _Paths | None]:
    code, out = _ssh(spec.host, 'printf "%s\\n%s\\n" "${WORK-}" "$HOME"')
    if code != 0:
        return (
            _problem(
                "cluster-paths",
                f"cannot read WORK and HOME: {_last_line(out)}",
                f"make sure ssh {spec.host} runs a command without a prompt, then check again",
            ),
            None,
        )
    lines = out.split("\n")
    work, home = (lines + ["", ""])[:2]
    paths = _Paths(
        _expand(spec.folder, work, home),
        _expand(spec.llama_server, work, home),
        _expand(spec.model_file, work, home),
    )
    unresolved = [
        name
        for name, value in (
            ("folder", paths.folder),
            ("llama_server", paths.llama),
            ("model_file", paths.model),
        )
        if value is None
    ]
    if unresolved:
        return (
            _problem(
                "cluster-paths",
                f"$WORK is not set on {spec.host}, so {', '.join(unresolved)} cannot be resolved",
                "use an absolute path (or ~/) for them in the cluster section",
            ),
            None,
        )
    return Finding("cluster-paths", True, f"folder {paths.folder}"), paths


def _check_curator(spec: ClusterSpec, folder: str) -> Finding:
    try:
        version, commit = running_curator()
    except importlib.metadata.PackageNotFoundError:
        return _problem(
            "cluster-curator",
            "this chd-curator has no install metadata, so its version is unknown",
            "run check-setup from an installed chd-curator (uv tool install, or pip install)",
        )
    venv = curator_venv(folder, commit, version)
    command = install_command(spec, commit, version=version, folder=folder)
    code, out = _ssh(
        spec.host,
        f"test -x {shlex.quote(venv)}/bin/chd-curator && "
        f"{shlex.quote(venv)}/bin/python -I -c {shlex.quote(_IDENTITY_CODE)}",
    )
    if code in _SSH_FAILED:
        return _ssh_problem("cluster-curator", spec.host, out)  # no install for a dropped line
    where = f"on {spec.host}: {command}"  # the fix line says where; --fix runs `command`
    if code != 0:
        return _problem("cluster-curator", f"no working chd-curator in {venv}", where, command)
    seen = out.split()
    remote_version = seen[0] if seen else ""
    remote_commit = seen[1] if len(seen) > 1 else None
    if remote_version != version or (commit is not None and remote_commit != commit):
        return _problem(
            "cluster-curator",
            f"{venv} holds {remote_version or '?'} ({remote_commit or 'no commit'}); "
            f"this curator is {version} ({commit or 'no commit'})",
            where,
            command,
        )
    how = f"commit {commit[:12]}" if commit else "version only (this install records no commit)"
    return Finding("cluster-curator", True, f"{venv} is {version}; compared by {how}")


def check_cluster_curator_again(spec: ClusterSpec) -> Finding:
    """The ``cluster-curator`` check alone, for after ``--fix``."""
    _, paths = _cluster_paths(spec)
    if paths is None or paths.folder is None:
        return _problem(
            "cluster-curator",
            "skipped: cluster paths unresolved",
            "fix the cluster-paths line first",
        )
    return _check_curator(spec, paths.folder)


def _expected_files(site: Site) -> list[tuple[str, int]] | None:
    """The (name, bytes) weights the screen role's register entry records, else None."""
    spec = site.roles.get("triage-screen")
    if spec is None:
        return None
    key = model_key(spec)
    try:
        entry = find_entry("triage-screen", key, load_register())
    except RegisterError:
        return None
    weights = (entry.backend.get("settings") or {}).get("weights") or {}
    files: list[tuple[str, int]] = []
    items: list[Any] = weights.get("files") or []
    if not items and weights.get("file"):
        items = [{"name": weights["file"], "bytes": weights.get("bytes")}]
    for item in items:
        if isinstance(item.get("bytes"), int) and isinstance(item.get("name"), str):
            files.append((item["name"], item["bytes"]))
    return files or None


def _check_model_files(site: Site, spec: ClusterSpec, model: str) -> Finding:
    folder, _, base = model.rpartition("/")
    code, out = _ssh(spec.host, f"cd {shlex.quote(folder)} && stat -L -c '%s %n' -- *")
    if code in _SSH_FAILED:
        return _ssh_problem("model-files", spec.host, out)
    listing: dict[str, int] = {}
    for line in out.splitlines():  # a broken link makes stat exit 1 but the rest still lists
        size, _, name = line.partition(" ")
        if size.isdigit() and name:
            listing[name] = int(size)
    if base not in listing:
        return _problem(
            "model-files",
            f"{model} does not exist on {spec.host}",
            "put the model file there, or correct model_file in the cluster section",
        )
    expected = _expected_files(site)
    if expected is None:
        return Finding("model-files", True, f"{model} exists; sizes unchecked (no register entry)")
    for name, want in expected:
        suffix = name[1:] if name.startswith("…") else None
        names = sorted(n for n in listing if (n.endswith(suffix) if suffix else n == name))
        if not names:
            return _problem(
                "model-files",
                f"no file in {folder} for {name}",
                "download the missing file next to model_file",
            )
        if not any(listing[n] == want for n in names):
            return _problem(
                "model-files",
                f"{names[0]} is {listing[names[0]]} bytes, the register records {want}",
                f"download {names[0]} again",
            )
    return Finding("model-files", True, f"{len(expected)} file(s) match the register's sizes")


def _check_partition(spec: ClusterSpec) -> Finding:
    code, out = _ssh(spec.host, f"sinfo -h -p {shlex.quote(spec.partition)} -o %l")
    if code in _SSH_FAILED:
        return _ssh_problem("partition", spec.host, out)
    if code != 0:
        return _problem(
            "partition",
            f"sinfo failed on {spec.host}: {_last_line(out)}",
            f"make sinfo runnable in a non-interactive ssh session (ssh {spec.host} sinfo), "
            "then check again",
        )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return _problem(
            "partition",
            f"{spec.host} knows no partition {spec.partition!r}",
            "correct partition in the cluster section",
        )
    known = [(h, ln) for ln in lines if (h := parse_time_limit(ln)) is not None]
    if not known:
        return _problem(
            "partition",
            f"unreadable time limit {lines[0]!r}",
            f"read sinfo -h -p {spec.partition} -o %l on {spec.host} and set max_hours at or "
            "below the limit it shows",
        )
    limit, shown = min(known)  # several lines (one per node set): the lowest limit binds
    if spec.max_hours > limit:
        return _problem(
            "partition",
            f"{spec.partition} allows {shown}, max_hours is {spec.max_hours:g}",
            f"lower max_hours to {limit:g} or less, or choose another partition",
        )
    return Finding("partition", True, f"{spec.partition} allows {shown}")


def _cluster_checks(site: Site, spec: ClusterSpec) -> list[Finding]:
    code, out = _ssh(spec.host, "true")
    if code != 0:
        why = f"skipped: ssh failed ({_last_line(out)})"
        names = ("cluster-paths", "cluster-curator", "llama-server", "model-files", "partition")
        return [
            _problem(
                "ssh",
                f"cannot reach {spec.host}: {_last_line(out)}",
                "set up key-based ssh to the host (BatchMode: no password prompt)",
            ),
            *[_problem(n, why, "fix the ssh line first") for n in names],
        ]
    found = [Finding("ssh", True, f"{spec.host} answers")]
    paths_finding, paths = _cluster_paths(spec)
    found.append(paths_finding)
    skipped = "skipped: cluster paths unresolved"
    first = "fix the cluster-paths line first"
    if paths is None or paths.folder is None:
        found.append(_problem("cluster-curator", skipped, first))
    else:
        found.append(_check_curator(spec, paths.folder))
    if paths is None or paths.llama is None:
        found.append(_problem("llama-server", skipped, first))
    else:
        llama = shlex.quote(paths.llama)
        code, out = _ssh(spec.host, f"test -f {llama} && test -x {llama}")  # a folder passes -x
        if code == 0:
            found.append(Finding("llama-server", True, f"{paths.llama} is executable"))
        elif code in _SSH_FAILED:
            found.append(_ssh_problem("llama-server", spec.host, out))
        else:
            found.append(
                _problem(
                    "llama-server",
                    f"{paths.llama} is not an executable file",
                    "correct llama_server in the cluster section",
                )
            )
    if paths is None or paths.model is None:
        found.append(_problem("model-files", skipped, first))
    else:
        found.append(_check_model_files(site, spec, paths.model))
    found.append(_check_partition(spec))
    return found


def run_checks(
    site_path: Path, *, shadow_roles: Sequence[str] = ("triage-screen",)
) -> list[Finding]:
    """Every check, in order: site, roles, claude, atlas, results, then the cluster's."""
    try:
        site = load_site(site_path)
    except SiteError as exc:
        return [
            _problem(
                "site",
                str(exc),
                f"correct {site_path}, or move it aside and write a new one with site-init",
            )
        ]
    found = _site_checks(site, shadow_roles)
    found += [_check_claude(site), _check_atlas(site), _check_results(site)]
    if site.cluster is not None:
        found += _cluster_checks(site, site.cluster)
    return found
