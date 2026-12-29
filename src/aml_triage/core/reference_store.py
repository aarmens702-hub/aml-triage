"""Reference store (memory v2): Mailo's RAG over a curated, hash-pinned corpus.

RAG and memory solve different problems: memory is written while the system works; the reference
store is a **curated, static corpus** nobody writes during a case. Here it is the Markdown files in
``reference/`` (short summaries of FINTRAC guidance sections with source URLs and access dates,
and the AMLworld typology definitions from the repo prompts).

- **Pinned.** ``reference/MANIFEST.json`` lists every file's SHA-256. ``pin_manifest`` (a human
  step, ``--by <person>``) writes it; ``build_index`` refuses to build if any file is missing,
  changed or unlisted, and records the manifest hash in the index. ``ReferenceStore.verify``
  re-checks the files against the index.
- **Chunked by section.** Each ``## `` heading of a document is one chunk, cited as
  ``ref:<doc>#<section>`` (``CITE_REF_RE``); ``resolve`` lets the citation checker treat ``ref:``
  ids as it treats ``tx:`` ids.
- **Lexical search.** SQLite FTS5 (BM25, porter stemming) with an AML synonym table for query
  expansion (structuring/smurfing, layering, fan-in/fan-out, mule, round-tripping, LCTR, ...).
  No embeddings now. ``ReferenceStore(vector_search=...)`` is the hook: a callable returning
  ranked ``ref:`` ids, fused with the lexical list by reciprocal rank fusion (``rrf_merge``,
  k = 60). Add it only if a recall test shows lexical search falls short.
- **Read-only to agents.** The index is opened ``mode=ro``; there is no agent write path. Every
  chunk is ``trusted`` (curated by a person, nothing written at run time).

CLI (people only)::

    python -m aml_triage.core.reference_store pin --by alice   # after reviewing the files
    python -m aml_triage.core.reference_store build
    python -m aml_triage.core.reference_store verify
    python -m aml_triage.core.reference_store search "smurfing below the threshold"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aml_triage.core.memory import DEFAULT_DIR, TRUSTED, _now

REPO = Path(__file__).resolve().parents[3]
DEFAULT_REF_DIR = REPO / "reference"
DEFAULT_INDEX = DEFAULT_DIR / "reference.sqlite"
MANIFEST = "MANIFEST.json"
MAX_LIMIT = 10
RRF_K = 60

CITE_REF_RE = re.compile(r"ref:([a-z0-9][a-z0-9-]{0,63})#([a-z0-9][a-z0-9-]{0,63})")
_DOC_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FTS_TOKEN = re.compile(r"\w+", re.UNICODE)

# AML synonym groups for query expansion. A query naming any term searches for all of its group.
AML_SYNONYMS: tuple[tuple[str, ...], ...] = (
    ("structuring", "smurfing", "splitting deposits", "below the threshold", "24-hour rule"),
    ("layering", "stacked-layering", "stacked layering", "bipartite"),
    ("fan-out", "fan out", "dispersal", "scatter", "one to many"),
    ("fan-in", "fan in", "funnel account", "gather", "many to one"),
    ("gather-scatter", "gather scatter", "fan-in then fan-out"),
    ("scatter-gather", "scatter gather", "intermediary accounts"),
    ("mule", "money mule", "pass-through account"),
    ("round-tripping", "round tripping", "cycle", "circular", "returns to the start"),
    ("lctr", "large cash transaction report", "large cash", "cash"),
    ("lvctr", "large virtual currency", "virtual currency", "crypto", "bitcoin"),
    ("eftr", "electronic funds transfer", "wire", "international transfer", "eft"),
    ("str", "suspicious transaction report", "reasonable grounds to suspect", "suspicious"),
    ("tipping off", "no disclosure", "section 8", "s.8", "disclose"),
    ("travel rule", "originator information", "beneficiary information"),
    ("deadline", "calendar days", "working days", "business days", "as soon as practicable"),
    ("record keeping", "retention", "keep a copy", "5 years"),
    ("iran", "ministerial directive", "high-risk transaction", "dprk", "russia"),
    ("aggregation", "aggregate", "24-hour window", "same conductor", "same beneficiary"),
)


class ReferenceStoreError(Exception):
    """Base error (``code`` is machine-readable)."""

    code = "reference_error"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class ReferenceIntegrityError(ReferenceStoreError):
    """A corpus file is missing, changed or not in the manifest."""

    code = "integrity"


@dataclass(frozen=True)
class Chunk:
    ref: str
    doc_id: str
    section: str
    title: str
    heading: str
    text: str
    source_url: str
    accessed: str
    publisher: str
    summary_note: str
    sha256: str


def slug(heading: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")
    return s[:64] or "section"


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def parse_doc(path: Path) -> list[Chunk]:
    """One Markdown file: a ``---`` front matter block (``id``, ``title``, ``publisher``,
    ``source_url``, ``accessed``, ``summary_note``) then ``## `` sections, one chunk each."""
    raw = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    if not m:
        raise ReferenceIntegrityError(f"{path.name}: no front matter", "bad_doc")
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.partition(":")
        if sep:
            meta[k.strip()] = v.strip()
    for k in ("id", "title", "source_url", "accessed"):
        if not meta.get(k):
            raise ReferenceIntegrityError(f"{path.name}: front matter lacks {k!r}", "bad_doc")
    doc_id = meta["id"]
    if not _DOC_ID.match(doc_id) or doc_id != path.stem:
        raise ReferenceIntegrityError(f"{path.name}: id must be the file stem", "bad_doc")
    chunks: list[Chunk] = []
    seen: set[str] = set()
    for part in re.split(r"(?m)^## ", m.group(2))[1:]:
        heading, _, body = part.partition("\n")
        heading, body = heading.strip(), " ".join(body.split())
        sec = slug(heading)
        if sec in seen:
            raise ReferenceIntegrityError(f"{path.name}: duplicate section {sec!r}", "bad_doc")
        seen.add(sec)
        chunks.append(
            Chunk(
                ref=f"ref:{doc_id}#{sec}",
                doc_id=doc_id,
                section=sec,
                title=meta["title"],
                heading=heading,
                text=body,
                source_url=meta["source_url"],
                accessed=meta["accessed"],
                publisher=meta.get("publisher", ""),
                summary_note=meta.get("summary_note", ""),
                sha256=_sha(body.encode("utf-8")),
            )
        )
    if not chunks:
        raise ReferenceIntegrityError(f"{path.name}: no '## ' sections", "bad_doc")
    return chunks


def corpus_hashes(ref_dir: Path) -> dict[str, str]:
    return {p.name: _sha(p.read_bytes()) for p in sorted(ref_dir.glob("*.md"))}


def pin_manifest(ref_dir: str | Path, by: str) -> dict[str, Any]:
    """Write ``MANIFEST.json`` pinning every corpus file (a person's step after review)."""
    from aml_triage.core.memory import is_agent_id

    by = str(by).strip()
    if not by or is_agent_id(by):
        raise ReferenceStoreError("the corpus is pinned by a named person", "agent_approver")
    ref_dir = Path(ref_dir)
    for p in sorted(ref_dir.glob("*.md")):
        parse_doc(p)  # refuse to pin a malformed file
    man = {"version": 1, "pinned_at": _now(), "pinned_by": by, "files": corpus_hashes(ref_dir)}
    (ref_dir / MANIFEST).write_text(json.dumps(man, indent=2, sort_keys=True) + "\n")
    return man


def check_corpus(ref_dir: Path) -> dict[str, Any]:
    """The manifest, after checking every file against it (raises on any difference)."""
    mpath = ref_dir / MANIFEST
    if not mpath.exists():
        raise ReferenceIntegrityError("no MANIFEST.json: pin the corpus first", "no_manifest")
    man = json.loads(mpath.read_text())
    want = man.get("files") or {}
    have = corpus_hashes(ref_dir)
    if set(have) - set(want):
        raise ReferenceIntegrityError(f"unpinned files: {sorted(set(have) - set(want))}")
    if set(want) - set(have):
        raise ReferenceIntegrityError(f"missing files: {sorted(set(want) - set(have))}")
    bad = sorted(n for n in want if want[n] != have[n])
    if bad:
        raise ReferenceIntegrityError(f"changed since pinned: {bad}")
    return man


_INDEX_SQL = """
CREATE TABLE chunks (
  ref TEXT PRIMARY KEY, doc_id TEXT NOT NULL, section TEXT NOT NULL, title TEXT NOT NULL,
  heading TEXT NOT NULL, text TEXT NOT NULL, source_url TEXT NOT NULL, accessed TEXT NOT NULL,
  publisher TEXT NOT NULL, summary_note TEXT NOT NULL, sha256 TEXT NOT NULL,
  file_sha256 TEXT NOT NULL
);
CREATE VIRTUAL TABLE chunks_fts USING fts5(
  heading, text, title, ref UNINDEXED, tokenize = 'porter unicode61'
);
CREATE TABLE synonyms (term TEXT NOT NULL, group_id INTEGER NOT NULL, PRIMARY KEY (term, group_id));
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def build_index(
    ref_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    synonyms: Sequence[Sequence[str]] = AML_SYNONYMS,
) -> dict[str, Any]:
    """Check the corpus against its manifest, then build the index into a new file and swap it
    in (atomic rename). The index file is left read-only (0400)."""
    ref_dir = Path(ref_dir) if ref_dir else DEFAULT_REF_DIR
    db_path = Path(db_path) if db_path else DEFAULT_INDEX
    man = check_corpus(ref_dir)
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".building")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    try:
        con.executescript(_INDEX_SQL)
        n = 0
        for name in sorted(man["files"]):
            fsha = man["files"][name]
            for c in parse_doc(ref_dir / name):
                con.execute(
                    "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        c.ref,
                        c.doc_id,
                        c.section,
                        c.title,
                        c.heading,
                        c.text,
                        c.source_url,
                        c.accessed,
                        c.publisher,
                        c.summary_note,
                        c.sha256,
                        fsha,
                    ),
                )
                con.execute(
                    "INSERT INTO chunks_fts(heading, text, title, ref) VALUES (?, ?, ?, ?)",
                    (c.heading, c.text, c.title, c.ref),
                )
                n += 1
        for gid, group in enumerate(synonyms):
            for term in group:
                con.execute("INSERT OR IGNORE INTO synonyms VALUES (?, ?)", (term.lower(), gid))
        man_sha = _sha(json.dumps(man, sort_keys=True).encode())
        for k, v in (
            ("manifest_sha256", man_sha),
            ("built_at", _now()),
            ("pinned_by", str(man.get("pinned_by"))),
            ("chunks", str(n)),
        ):
            con.execute("INSERT INTO meta VALUES (?, ?)", (k, v))
        con.commit()
    finally:
        con.close()
    os.chmod(tmp, 0o400)
    os.replace(tmp, db_path)
    return {"chunks": n, "manifest_sha256": man_sha, "index": str(db_path)}


def rrf_merge(lists: Iterable[Sequence[str]], k: int = RRF_K) -> list[str]:
    """Reciprocal rank fusion: ``score(d) = sum 1 / (k + rank)``, rank from 1. Ties by first
    appearance. The embedding hook's results are fused with the lexical list this way."""
    score: dict[str, float] = {}
    first: dict[str, int] = {}
    pos = 0
    for lst in lists:
        for rank, d in enumerate(lst, start=1):
            score[d] = score.get(d, 0.0) + 1.0 / (k + rank)
            first.setdefault(d, pos)
            pos += 1
    return sorted(score, key=lambda d: (-score[d], first[d]))


def _quote(term: str) -> str:
    return '"' + term.replace('"', "") + '"'


class ReferenceStore:
    """Read-only access to the built index (agents' ``reference_search`` / ``reference_get``)."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        vector_search: Callable[[str, int], list[str]] | None = None,
    ):
        self.path = Path(db_path) if db_path else DEFAULT_INDEX
        if not self.path.exists():
            raise ReferenceStoreError(f"no reference index at {self.path}: build it", "no_index")
        self.con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA query_only = 1")
        self.vector_search = vector_search
        self._groups = self._load_synonyms()

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> ReferenceStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _load_synonyms(self) -> list[list[str]]:
        groups: dict[int, list[str]] = {}
        for r in self.con.execute("SELECT term, group_id FROM synonyms ORDER BY group_id, term"):
            groups.setdefault(r["group_id"], []).append(r["term"])
        return list(groups.values())

    def meta(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.con.execute("SELECT key, value FROM meta")}

    def expand(self, query: str) -> list[str]:
        """The query's words plus every synonym group a word or phrase of it names."""
        q = " " + " ".join(_FTS_TOKEN.findall((query or "").lower())) + " "
        terms = list(dict.fromkeys(_FTS_TOKEN.findall((query or "").lower())))[:32]
        for group in self._groups:
            if any(f" {' '.join(_FTS_TOKEN.findall(t))} " in q for t in group):
                terms += [t for t in group if t not in terms]
        return terms

    def _lexical(self, query: str, limit: int, expand: bool) -> list[str]:
        terms = self.expand(query) if expand else _FTS_TOKEN.findall(query or "")[:32]
        match = " OR ".join(
            _quote(" ".join(_FTS_TOKEN.findall(t))) for t in terms if _FTS_TOKEN.findall(t)
        )
        if not match:
            return []
        rows = self.con.execute(
            "SELECT ref FROM chunks_fts WHERE chunks_fts MATCH ? "
            "ORDER BY bm25(chunks_fts, 2.0, 1.0, 0.5) LIMIT ?",
            (match, limit),
        ).fetchall()
        return [r["ref"] for r in rows]

    def search(self, query: str, limit: int = 5, *, expand: bool = True) -> dict[str, Any]:
        """Best-matching sections. Each hit: ``ref`` (cite it), title, heading, text, source
        URL, accessed date, ``label: trusted``."""
        limit = max(1, min(int(limit), MAX_LIMIT))
        refs = self._lexical(query, limit * 2, expand)
        if self.vector_search is not None:
            refs = rrf_merge(
                [refs, [r for r in self.vector_search(query, limit * 2) if self.resolve(r)]]
            )
        hits = [self.get(r) for r in refs[:limit]]
        m = self.meta()
        return {
            "query": query,
            "expanded_terms": self.expand(query) if expand else None,
            "results": hits,
            "returned": len(hits),
            "untrusted_count": 0,
            "corpus": {
                "manifest_sha256": m.get("manifest_sha256"),
                "pinned_by": m.get("pinned_by"),
            },
        }

    def get(self, ref: str) -> dict[str, Any]:
        r = self.con.execute("SELECT * FROM chunks WHERE ref = ?", (str(ref),)).fetchone()
        if r is None:
            raise ReferenceStoreError(f"no reference section {ref!r}", "not_found")
        return {
            "ref": r["ref"],
            "title": r["title"],
            "heading": r["heading"],
            "text": r["text"],
            "source_url": r["source_url"],
            "accessed": r["accessed"],
            "publisher": r["publisher"],
            "note": r["summary_note"],
            "label": TRUSTED,
            "sha256": r["sha256"],
        }

    def resolve(self, ref: str) -> bool:
        """Does ``ref:<doc>#<section>`` name a section of the pinned corpus? (citation check)"""
        return (
            self.con.execute("SELECT 1 FROM chunks WHERE ref = ?", (str(ref),)).fetchone()
            is not None
        )

    def check_citations(self, text: str) -> dict[str, list[str]]:
        """Every ``ref:`` citation in a draft, split into resolved and unknown."""
        refs = list(dict.fromkeys(m.group(0) for m in CITE_REF_RE.finditer(str(text))))
        return {
            "resolved": [r for r in refs if self.resolve(r)],
            "unknown": [r for r in refs if not self.resolve(r)],
        }

    def verify(self, ref_dir: str | Path | None = None) -> dict[str, Any]:
        """Re-check the corpus files against the manifest and the manifest against the index."""
        ref_dir = Path(ref_dir) if ref_dir else DEFAULT_REF_DIR
        man = check_corpus(ref_dir)
        man_sha = _sha(json.dumps(man, sort_keys=True).encode())
        ok = man_sha == self.meta().get("manifest_sha256")
        return {"ok": ok, "manifest_sha256": man_sha, "index": self.meta().get("manifest_sha256")}


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def main(argv: Iterable[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m aml_triage.core.reference_store")
    p.add_argument("--ref-dir", type=Path, default=DEFAULT_REF_DIR)
    p.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    sub = p.add_subparsers(dest="cmd", required=True)
    pin = sub.add_parser("pin", help="pin the corpus files in MANIFEST.json (after review)")
    pin.add_argument("--by", required=True)
    sub.add_parser("build", help="build the index from the pinned corpus")
    sub.add_parser("verify", help="check files, manifest and index agree")
    se = sub.add_parser("search")
    se.add_argument("query")
    se.add_argument("--limit", type=int, default=5)
    ns = p.parse_args(list(argv) if argv is not None else None)
    try:
        if ns.cmd == "pin":
            _print(pin_manifest(ns.ref_dir, ns.by))
        elif ns.cmd == "build":
            _print(build_index(ns.ref_dir, ns.index))
        elif ns.cmd == "verify":
            with ReferenceStore(ns.index) as rs:
                res = rs.verify(ns.ref_dir)
            _print(res)
            return 0 if res["ok"] else 1
        elif ns.cmd == "search":
            with ReferenceStore(ns.index) as rs:
                _print(rs.search(ns.query, ns.limit))
    except ReferenceStoreError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
