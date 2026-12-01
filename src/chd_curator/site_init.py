"""Write a site file from a few answers.

``site_text`` turns answers into the YAML text of a site file: every role as ``use: <entry
name>``, in the order reviewer, atlas, results, roles, cluster. It checks nothing itself; the
command loads the text with :func:`chd_curator.site.load_site` before it keeps the file, so what
is written is what the loader accepts and never looser.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field

from ruamel.yaml import YAML

from chd_curator.register import Entry

CLUSTER_OPTIONS = (
    "cluster-host",
    "cluster-folder",
    "partition",
    "memory",
    "max-hours",
    "llama-server",
    "model-file",
)


@dataclass(frozen=True)
class ClusterAnswers:
    host: str
    folder: str
    partition: str
    memory: str
    max_hours: float
    llama_server: str
    model_file: str
    modules: tuple[str, ...] = ()


@dataclass(frozen=True)
class SiteAnswers:
    reviewer: str
    atlas: str
    results: str
    roles: dict[str, str] = field(default_factory=dict)  # role -> register entry name
    cluster: ClusterAnswers | None = None


def choice_label(entry: Entry) -> str:
    """An entry's name with what its verdict allows: ``fail`` can only run in shadow."""
    return f"{entry.name} ({'shadow only' if entry.verdict == 'fail' else entry.verdict})"


def site_text(answers: SiteAnswers) -> str:
    doc: dict[str, object] = {
        "reviewer": answers.reviewer,
        "atlas": answers.atlas,
        "results": answers.results,
        "roles": {role: {"use": name} for role, name in answers.roles.items()},
    }
    c = answers.cluster
    if c is not None:
        cluster: dict[str, object] = {
            "host": c.host,
            "folder": c.folder,
            "partition": c.partition,
            "memory": c.memory,
            "max_hours": c.max_hours,
            "llama_server": c.llama_server,
            "model_file": c.model_file,
        }
        if c.modules:
            cluster["modules"] = list(c.modules)
        doc["cluster"] = cluster
    yaml = YAML()
    yaml.default_flow_style = False
    out = io.StringIO()
    yaml.dump(doc, out)
    return out.getvalue()
