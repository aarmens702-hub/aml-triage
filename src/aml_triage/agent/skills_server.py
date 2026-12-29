"""Skills tool server (MCP stdio): curated role skills in the Agent Skills format, read-only,
served behind each agent's gateway (docs/skills.md).

The SDK's native skills load only through ``setting_sources`` and need Read access, which would
break the clean-run guarantees (``setting_sources=[]``, no file tools). So the same ``SKILL.md``
files are served by this small MCP server instead, one per agent, started for one role:

- ``skill_list(typology?)``: level 1 of progressive disclosure, the role's skills as ``name`` and
  ``description`` only (plus promoted playbooks, when ``--playbooks`` is given).
- ``skill_get(name, file?)``: level 2 (the procedure body) or level 3 (one file under the skill's
  ``references/``).

Guarantees:

- **Role-scoped.** Only skills under ``<skills-dir>/<role>/`` exist for this server. Another
  role's skill gets the same ``found: false`` reply as an unknown name (byte-identical, tested).
  Cedar narrows it again per call (``skills_tool_spec``: ``skill_get`` resolves to
  ``ToolGroup::"skills_<owning role>"``).
- **Manifest-verified.** ``<skills-dir>/MANIFEST.json`` pins the sha256 of every file in the
  tree. The server refuses to start when any file is unpinned, missing or changed, and every
  call re-hashes the tree and answers ``refused`` if it no longer matches what was verified at
  start. A person re-pins after review (``--pin-by``); an agent id can't pin.
- **Read-only and trusted.** There is no write tool. Every result carries
  ``label: "trusted"``, ``provenance: "curated"`` (playbooks: ``"playbook:<origin>"``) and
  ``untrusted_count: 0``, and each body's ``sha256``, so the gateway's audit line pins what was
  read.
- **Playbooks (optional hook).** ``--playbooks <file.json>`` adds promoted memory playbooks
  through the ``PlaybookSource`` interface. Only ``label == "trusted"`` playbooks of origin
  ``curated`` or ``code`` whose role is this server's role and whose body matches its sha256 are
  served; LLM-written candidates never are. Only ``PLAYBOOK_ROLES`` may be started with it.

Run:  python -m aml_triage.agent.skills_server --role transaction_analyst [--skills-dir skills]
          [--playbooks outputs/memory/playbooks.json]
      python -m aml_triage.agent.skills_server --check [--skills-dir skills]
      python -m aml_triage.agent.skills_server --pin-by <person> [--skills-dir skills]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Protocol

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from aml_triage.agent.contract import (
    INVALID_ARGUMENT,
    REFUSED,
    ContractError,
    ContractServer,
    describe,
)
from aml_triage.agent.prompt import TYPOLOGIES

SERVER_NAME = "aml-skills"
REPO = Path(__file__).resolve().parents[3]
DEFAULT_SKILLS_DIR = REPO / "skills"
MANIFEST = "MANIFEST.json"
SKILL_FILE = "SKILL.md"
IGNORED_FILES = frozenset({".DS_Store"})

SKILL_ROLES = (
    "case_lead",
    "transaction_analyst",
    "pattern_specialist",
    "report_writer",
    "verifier",
)
# Roles that may be served promoted playbooks (the lead sees titles, the analyst and the
# specialist fetch bodies). Never the verifier (independence) or the writer.
PLAYBOOK_ROLES = ("case_lead", "transaction_analyst", "pattern_specialist")
PLAYBOOK_ORIGINS = frozenset({"curated", "code"})
PLAYBOOK_PREFIX = "playbook:"

TRUSTED = "trusted"
PROVENANCE = "curated"

# Agent Skills limits (agentskills.io): name 1-64 chars of lowercase letters, digits and single
# hyphens, equal to its directory; description 1-1024 chars; body under 500 lines.
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_BODY_LINES = 500
MAX_COMPATIBILITY = 500
FILE_RE = re.compile(r"^references/[a-z0-9]+(?:-[a-z0-9]+)*\.md$")
PLAYBOOK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
TOP_KEYS = frozenset({"name", "description", "license", "compatibility", "metadata"})
METADATA_KEYS = frozenset({"role", "typologies", "tools", "refs", "version"})
_YAML_SPECIAL = tuple("[]{}&*!|>@`%,'\"#?:-")

SKILL_LIST = "skill_list"
SKILL_GET = "skill_get"
SKILL_TOOLS = (SKILL_LIST, SKILL_GET)
INDEX_GROUP = "skills_index"
PLAYBOOK_GROUP = "skills_playbooks"

EXAMPLES = {
    SKILL_LIST: 'skill_list(typology="cycle")',
    SKILL_GET: 'skill_get(name="trace-cycle")',
}
DESCRIPTIONS = {
    SKILL_LIST: (
        "Your role's skills: short procedures for common investigation steps, curated by the "
        "bank (trusted, read-only). Returns each skill's name and a one-line description of "
        "when to use it. Fetch the full procedure with skill_get(name) only when it helps. "
        "typology (optional) keeps only skills for that typology plus general ones. Entries "
        "named 'playbook:<id>' are promoted playbooks."
    ),
    SKILL_GET: (
        "One skill's full procedure by its name from skill_list (trusted, read-only). "
        "file='references/<name>.md' returns one extra reference file the procedure points "
        "to. An unknown name answers found=false."
    ),
}
_RO = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
NOT_FOUND = {"found": False, "message": "no such skill for this role; call skill_list"}
NO_FILE = {"found": False, "message": "no such file for this skill; skill_get(name) lists them"}


class SkillsIntegrityError(Exception):
    """The skills tree does not match its manifest, or a skill file is malformed."""

    def __init__(self, message: str, code: str = "integrity"):
        super().__init__(message)
        self.code = code


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# ---- front matter ---------------------------------------------------------------------------


def _scalar(raw: str, where: str) -> str:
    """One front-matter value: a plain or quoted string. Anything YAML would read as another
    type or structure is refused, so the restricted parser and a YAML parser always agree."""
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        inner = v[1:-1]
        if '"' in inner or "\\" in inner:
            raise SkillsIntegrityError(f"{where}: unsupported quoting", "bad_skill")
        return inner
    if not v or v.startswith(_YAML_SPECIAL) or ": " in v or " #" in v or v.endswith(":"):
        raise SkillsIntegrityError(f"{where}: quote this value or reword it", "bad_skill")
    if v.lower() in ("true", "false", "yes", "no", "on", "off", "null", "~") or re.fullmatch(
        r"[-+]?[0-9][0-9_.eE+-]*", v
    ):
        raise SkillsIntegrityError(f"{where}: value would not be read as a string", "bad_skill")
    return v


def parse_front_matter(text: str, where: str = "SKILL.md") -> tuple[dict[str, Any], str]:
    """Split ``---`` front matter from the body. Supports the Agent Skills subset only:
    ``key: value`` lines and one level of ``metadata:`` string pairs (two-space indent)."""
    m = re.match(r"\A---\n(.*?)\n---\n(.*)\Z", text, re.S)
    if not m:
        raise SkillsIntegrityError(f"{where}: no '---' front matter", "bad_skill")
    meta: dict[str, Any] = {}
    nested: dict[str, str] | None = None
    for line in m.group(1).split("\n"):
        if not line.strip():
            continue
        if line.startswith("  "):
            if nested is None:
                raise SkillsIntegrityError(f"{where}: indented line outside a map", "bad_skill")
            key, sep, val = line.strip().partition(":")
            if not sep or not re.fullmatch(r"[a-z][a-z0-9_-]*", key) or key in nested:
                raise SkillsIntegrityError(f"{where}: bad metadata line {line!r}", "bad_skill")
            nested[key] = _scalar(val, f"{where}: metadata.{key}")
            continue
        key, sep, val = line.partition(":")
        if not sep or not re.fullmatch(r"[a-z][a-z-]*", key) or key in meta:
            raise SkillsIntegrityError(f"{where}: bad front-matter line {line!r}", "bad_skill")
        if val.strip():
            meta[key] = _scalar(val, f"{where}: {key}")
            nested = None
        else:
            meta[key] = nested = {}
    return meta, m.group(2).lstrip("\n")


@dataclass(frozen=True)
class Skill:
    name: str
    role: str
    description: str
    typologies: tuple[str, ...]
    tools: tuple[str, ...]
    refs: tuple[str, ...]
    rel_dir: str  # "<role>/<name>"
    sha256: str  # of SKILL.md
    files: tuple[str, ...]  # "references/<x>.md", relative to the skill directory


def _words(meta: Mapping[str, str], key: str) -> tuple[str, ...]:
    return tuple(meta.get(key, "").split())


def validate_skill(rel_dir: str, text: str, files: Iterable[str] = ()) -> Skill:
    """Parse and check one ``SKILL.md`` (``rel_dir`` is ``<role>/<name>``)."""
    where = f"{rel_dir}/{SKILL_FILE}"
    meta, body = parse_front_matter(text, where)
    role, _, dirname = rel_dir.partition("/")
    unknown = set(meta) - TOP_KEYS
    if unknown:
        raise SkillsIntegrityError(f"{where}: unsupported keys {sorted(unknown)}", "bad_skill")
    name, desc = meta.get("name"), meta.get("description")
    if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > MAX_NAME:
        raise SkillsIntegrityError(f"{where}: name must be lowercase-hyphenated", "bad_skill")
    if name != dirname:
        raise SkillsIntegrityError(f"{where}: name must equal its directory", "bad_skill")
    if not isinstance(desc, str) or not desc.strip() or len(desc) > MAX_DESCRIPTION:
        raise SkillsIntegrityError(f"{where}: description must be 1-1024 chars", "bad_skill")
    if len(str(meta.get("compatibility", ""))) > MAX_COMPATIBILITY:
        raise SkillsIntegrityError(f"{where}: compatibility over 500 chars", "bad_skill")
    md = meta.get("metadata", {})
    if not isinstance(md, dict) or set(md) - METADATA_KEYS:
        raise SkillsIntegrityError(f"{where}: unsupported metadata keys", "bad_skill")
    if md.get("role") != role or role not in SKILL_ROLES:
        raise SkillsIntegrityError(f"{where}: metadata.role must be its role folder", "bad_skill")
    typ = _words(md, "typologies")
    if set(typ) - set(TYPOLOGIES):
        bad = sorted(set(typ) - set(TYPOLOGIES))
        raise SkillsIntegrityError(f"{where}: unknown typology {bad}", "bad_skill")
    if not body.strip() or len(body.splitlines()) >= MAX_BODY_LINES:
        raise SkillsIntegrityError(f"{where}: body must be 1-499 lines", "bad_skill")
    return Skill(
        name=name,
        role=role,
        description=" ".join(desc.split()),
        typologies=typ,
        tools=_words(md, "tools"),
        refs=_words(md, "refs"),
        rel_dir=rel_dir,
        sha256=_sha(text.encode("utf-8")),
        files=tuple(sorted(files)),
    )


# ---- manifest -------------------------------------------------------------------------------


def tree_hashes(skills_dir: str | Path) -> dict[str, str]:
    """sha256 of every file in the tree except the manifest (posix paths, relative)."""
    root = Path(skills_dir)
    if not root.is_dir():
        raise SkillsIntegrityError(f"no skills directory {root}", "no_skills")
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            raise SkillsIntegrityError(f"symlink in the skills tree: {rel}")
        if p.is_dir() or p.name in IGNORED_FILES or rel == MANIFEST:
            continue
        out[rel] = _sha(p.read_bytes())
    return out


def _skill_dirs(files: Iterable[str]) -> dict[str, list[str]]:
    """``<role>/<name>`` -> its reference files; refuses any file outside the layout."""
    dirs: dict[str, list[str]] = {}
    rest = []
    for rel in files:
        parts = rel.split("/")
        if len(parts) == 3 and parts[2] == SKILL_FILE:
            dirs.setdefault(f"{parts[0]}/{parts[1]}", [])
        else:
            rest.append(rel)
    for rel in rest:
        parts = rel.split("/")
        key = "/".join(parts[:2])
        sub = "/".join(parts[2:])
        if len(parts) < 4 or key not in dirs or not FILE_RE.match(sub):
            raise SkillsIntegrityError(f"file outside the skills layout: {rel}", "bad_layout")
        dirs[key].append(sub)
    return dirs


def load_skills_from(skills_dir: str | Path, files: Mapping[str, str]) -> dict[str, Skill]:
    root = Path(skills_dir)
    skills: dict[str, Skill] = {}
    for rel_dir, refs in sorted(_skill_dirs(files).items()):
        text = (root / rel_dir / SKILL_FILE).read_text(encoding="utf-8")
        s = validate_skill(rel_dir, text, refs)
        if s.name in skills:  # names are global, so the gateway can route a name to one role
            raise SkillsIntegrityError(f"skill name {s.name!r} used twice", "bad_layout")
        skills[s.name] = s
    return skills


def check_tree(skills_dir: str | Path) -> dict[str, Any]:
    """The manifest, after checking every file against it (raises on any difference)."""
    root = Path(skills_dir)
    mpath = root / MANIFEST
    if not mpath.is_file():
        raise SkillsIntegrityError("no MANIFEST.json: pin the skills first", "no_manifest")
    try:
        man = json.loads(mpath.read_text(encoding="utf-8"))
        want = dict(man["files"])
    except (ValueError, KeyError, TypeError) as exc:
        raise SkillsIntegrityError(f"unreadable MANIFEST.json ({exc})", "no_manifest") from exc
    have = tree_hashes(root)
    if set(have) - set(want):
        raise SkillsIntegrityError(f"unpinned files: {sorted(set(have) - set(want))}")
    if set(want) - set(have):
        raise SkillsIntegrityError(f"missing files: {sorted(set(want) - set(have))}")
    bad = sorted(n for n in want if want[n] != have[n])
    if bad:
        raise SkillsIntegrityError(f"changed since pinned: {bad}")
    return man


def load_skills(skills_dir: str | Path = DEFAULT_SKILLS_DIR) -> dict[str, Skill]:
    """Every skill in a verified tree, by name (raises ``SkillsIntegrityError``)."""
    man = check_tree(skills_dir)
    return load_skills_from(skills_dir, man["files"])


def pin_manifest(skills_dir: str | Path, by: str) -> dict[str, Any]:
    """Write ``MANIFEST.json`` pinning every file (a person's step after reviewing the skills)."""
    from aml_triage.core.memory import is_agent_id

    by = str(by).strip()
    if not by or is_agent_id(by):
        raise SkillsIntegrityError("skills are pinned by a named person", "agent_approver")
    files = tree_hashes(skills_dir)
    load_skills_from(skills_dir, files)  # refuse to pin a malformed tree
    man = {
        "version": 1,
        "pinned_at": datetime.now(UTC).isoformat(),
        "pinned_by": by,
        "files": files,
    }
    (Path(skills_dir) / MANIFEST).write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
    return man


# ---- playbooks (memory v2 hook) -------------------------------------------------------------


@dataclass(frozen=True)
class Playbook:
    """A promoted playbook (memory v2 ``bank_knowledge``, ``kind = playbook``)."""

    id: str
    title: str
    description: str
    body: str
    role: str
    typologies: tuple[str, ...] = ()
    label: str = "untrusted"  # only "trusted" is ever served
    origin: str = "llm"  # "curated" (a person wrote it) or "code"; anything else is withheld
    sha256: str = ""  # "sha256:<hex>" of body (utf-8); a mismatch is withheld

    @property
    def name(self) -> str:
        return PLAYBOOK_PREFIX + self.id


class PlaybookSource(Protocol):
    """What the skills server needs from memory: the playbooks tagged with a role. Called on
    every request, so a playbook promoted or retired mid-case shows up at once."""

    def playbooks(self, role: str) -> Iterable[Playbook]: ...


def servable(pb: Playbook, role: str) -> bool:
    return (
        pb.role == role
        and pb.label == TRUSTED
        and pb.origin in PLAYBOOK_ORIGINS
        and bool(PLAYBOOK_ID_RE.match(pb.id))
        and bool(pb.title.strip())
        and bool(pb.body.strip())
        and pb.sha256 == _sha(pb.body.encode("utf-8"))
        and set(pb.typologies) <= set(TYPOLOGIES)
    )


class JsonPlaybookSource:
    """``PlaybookSource`` over a JSON file: a list of playbook objects (the ``Playbook`` fields).
    A missing file means no playbooks; a malformed one refuses the call."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def playbooks(self, role: str) -> list[Playbook]:
        if not self.path.exists():
            return []
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            return [
                Playbook(**{**r, "typologies": tuple(r.get("typologies", ()))})
                for r in rows
                if isinstance(r, dict) and r.get("role") == role
            ]
        except (ValueError, TypeError) as exc:
            raise ContractError(REFUSED, f"playbook file unreadable ({exc})") from exc


# ---- gateway integration helpers ------------------------------------------------------------


def skill_group(role: str) -> str:
    return f"skills_{role}"


def skill_owners(skills_dir: str | Path = DEFAULT_SKILLS_DIR) -> dict[str, str]:
    """skill name -> owning role, from the verified tree (for ``skills_tool_spec``)."""
    return {n: s.role for n, s in load_skills(skills_dir).items()}


def skills_tool_spec(tool: str, args: Mapping[str, Any] | None, owners: Mapping[str, str]) -> Any:
    """``policy.ToolSpec`` for one skills call. ``skill_list`` reads ``skills_index``;
    ``skill_get`` reads ``skills_<owning role>`` (``owners`` from ``skill_owners``) or
    ``skills_playbooks`` for a ``playbook:<id>`` name. Anything else gets no group: Cedar
    denies it."""
    from aml_triage.core.policy import ToolSpec

    if tool == SKILL_LIST:
        return ToolSpec("read", (INDEX_GROUP,))
    if tool != SKILL_GET:
        return ToolSpec("read", ())
    name = (args or {}).get("name")
    if isinstance(name, str) and name.startswith(PLAYBOOK_PREFIX):
        ok = PLAYBOOK_ID_RE.match(name[len(PLAYBOOK_PREFIX) :])
        return ToolSpec("read", (PLAYBOOK_GROUP,) if ok else ())
    role = owners.get(name) if isinstance(name, str) else None
    return ToolSpec("read", (skill_group(role),) if role else ())


def skills_tool_specs_all(tool: str) -> list[Any]:
    """Every spec a tool can resolve to, for ``tools/list`` visibility."""
    from aml_triage.core.policy import ToolSpec

    if tool == SKILL_LIST:
        return [ToolSpec("read", (INDEX_GROUP,))]
    if tool == SKILL_GET:
        groups = [skill_group(r) for r in SKILL_ROLES] + [PLAYBOOK_GROUP]
        return [ToolSpec("read", (g,)) for g in groups]
    return [ToolSpec("read", ())]


# ---- the server -----------------------------------------------------------------------------


def _labels(provenance: str = PROVENANCE) -> dict[str, Any]:
    return {"label": TRUSTED, "provenance": provenance, "untrusted_count": 0}


def build_server(
    skills_dir: str | Path = DEFAULT_SKILLS_DIR,
    role: str = "",
    playbooks: PlaybookSource | None = None,
) -> MCPServer:
    if role not in SKILL_ROLES:
        raise ValueError(f"role must be one of {SKILL_ROLES}")
    if playbooks is not None and role not in PLAYBOOK_ROLES:
        raise ValueError(f"playbooks are served only to {PLAYBOOK_ROLES}")
    root = Path(skills_dir)
    man = check_tree(root)
    pinned = dict(man["files"])
    manifest_sha = _sha((root / MANIFEST).read_bytes())
    mine = {n: s for n, s in load_skills_from(root, pinned).items() if s.role == role}

    mcp = ContractServer(
        SERVER_NAME,
        instructions=(
            f"Curated, read-only skills for the {role} role (trusted). List them with "
            "skill_list; fetch one procedure with skill_get only when it helps."
        ),
        examples=EXAMPLES,
    )

    def verified() -> None:
        """Re-hash the tree: any change since start (or a re-pin) refuses the call."""
        try:
            now = tree_hashes(root)
            same_manifest = _sha((root / MANIFEST).read_bytes()) == manifest_sha
        except (OSError, SkillsIntegrityError) as exc:
            raise ContractError(REFUSED, f"skills unavailable ({exc})") from exc
        if now != pinned or not same_manifest:
            raise ContractError(
                REFUSED,
                "the skills changed since they were verified; a person must review and re-pin "
                "them, then restart this server. Continue without skills.",
            )

    def read(rel: str) -> str:
        data = (root / rel).read_bytes()
        if _sha(data) != pinned.get(rel):
            raise ContractError(REFUSED, "a skill file does not match its pinned hash")
        return data.decode("utf-8")

    def served_playbooks(typology: str | None = None) -> list[Playbook]:
        if playbooks is None:
            return []
        out = [p for p in playbooks.playbooks(role) if servable(p, role)]
        if typology:
            out = [p for p in out if not p.typologies or typology in p.typologies]
        return sorted(out, key=lambda p: p.id)

    def check_typology(typology: str | None) -> None:
        if typology is not None and typology not in TYPOLOGIES:
            raise ContractError(INVALID_ARGUMENT, f"typology must be one of {list(TYPOLOGIES)}")

    @mcp.tool(
        name=SKILL_LIST,
        description=describe(DESCRIPTIONS[SKILL_LIST], EXAMPLES[SKILL_LIST]),
        annotations=_RO,
    )
    def skill_list(
        typology: Annotated[
            str | None,
            Field(description="Optional typology, e.g. 'cycle' or 'fan-out'.", max_length=32),
        ] = None,
    ) -> dict[str, Any]:
        check_typology(typology)
        verified()
        entries = [
            {"name": s.name, "description": s.description}
            for s in sorted(mine.values(), key=lambda s: s.name)
            if typology is None or not s.typologies or typology in s.typologies
        ]
        entries += [
            {"name": p.name, "description": " ".join(f"{p.title}. {p.description}".split())}
            for p in served_playbooks(typology)
        ]
        return {
            "role": role,
            "skills": entries,
            "n_skills": len(entries),
            **_labels(),
            "manifest_sha256": manifest_sha,
        }

    @mcp.tool(
        name=SKILL_GET,
        description=describe(DESCRIPTIONS[SKILL_GET], EXAMPLES[SKILL_GET]),
        annotations=_RO,
    )
    def skill_get(
        name: Annotated[str, Field(description="A name from skill_list.", max_length=96)],
        file: Annotated[
            str | None,
            Field(description="Optional 'references/<name>.md' of this skill.", max_length=96),
        ] = None,
    ) -> dict[str, Any]:
        if name.startswith(PLAYBOOK_PREFIX):
            if not PLAYBOOK_ID_RE.match(name[len(PLAYBOOK_PREFIX) :]):
                raise ContractError(INVALID_ARGUMENT, "playbook names are 'playbook:<id>'")
            if file is not None:
                raise ContractError(INVALID_ARGUMENT, "playbooks have no reference files")
            pb = next((p for p in served_playbooks() if p.name == name), None)
            if pb is None:
                return dict(NOT_FOUND)
            return {
                "found": True,
                "name": pb.name,
                "description": pb.title,
                "body": pb.body,
                "typologies": list(pb.typologies),
                "sha256": pb.sha256,
                **_labels(f"playbook:{pb.origin}"),
            }
        if not NAME_RE.match(name) or len(name) > MAX_NAME:
            raise ContractError(
                INVALID_ARGUMENT, "name must be a skill name from skill_list (lowercase-hyphen)"
            )
        if file is not None and not FILE_RE.match(file):
            raise ContractError(INVALID_ARGUMENT, "file must look like 'references/<name>.md'")
        verified()
        skill = mine.get(name)
        if skill is None:
            return dict(NOT_FOUND)  # another role's skill reads exactly like an unknown one
        if file is not None:
            if file not in skill.files:
                return dict(NO_FILE)
            rel = f"{skill.rel_dir}/{file}"
            return {
                "found": True,
                "name": skill.name,
                "file": file,
                "text": read(rel),
                "sha256": pinned[rel],
                **_labels(),
            }
        rel = f"{skill.rel_dir}/{SKILL_FILE}"
        _, body = parse_front_matter(read(rel), rel)
        return {
            "found": True,
            "name": skill.name,
            "description": skill.description,
            "body": body,
            "files": list(skill.files),
            "sha256": pinned[rel],
            **_labels(),
        }

    return mcp


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Read-only role skills MCP server (stdio).")
    p.add_argument("--role", choices=SKILL_ROLES, help="the one role this server serves")
    p.add_argument("--skills-dir", type=Path, default=DEFAULT_SKILLS_DIR)
    p.add_argument("--playbooks", type=Path, help="JSON file of promoted playbooks")
    p.add_argument("--check", action="store_true", help="verify the tree and exit")
    p.add_argument("--pin-by", help="a person's name: validate and write MANIFEST.json")
    ns = p.parse_args(argv)
    if not (ns.role or ns.check or ns.pin_by):
        p.error("--role is required (or --check / --pin-by)")
    return ns


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = parse_args(argv)
    try:
        if args.pin_by:
            man = pin_manifest(args.skills_dir, args.pin_by)
            print(json.dumps({"pinned": len(man["files"]), "by": man["pinned_by"]}))
            return 0
        if args.check:
            skills = load_skills(args.skills_dir)
            by_role = {r: sorted(n for n, s in skills.items() if s.role == r) for r in SKILL_ROLES}
            print(json.dumps({"ok": True, "skills": by_role}, indent=2))
            return 0
        source = JsonPlaybookSource(args.playbooks) if args.playbooks else None
        server = build_server(args.skills_dir, args.role, source)
    except SkillsIntegrityError as exc:
        print(f"aml skills server: refused ({exc.code}): {exc}", file=sys.stderr)
        return 1
    print(f"aml skills server: role={args.role}", file=sys.stderr)
    server.run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
