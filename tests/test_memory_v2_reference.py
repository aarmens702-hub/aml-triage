"""Memory v2 reference store: curated, hash-pinned corpus in reference/, chunked by section, FTS5
with an AML synonym table, ref:<doc>#<section> citations, read-only, RRF hook for embeddings."""

from __future__ import annotations

import shutil
import sqlite3

import pytest

from aml_triage.core import reference_store as rs
from aml_triage.core.reference_store import (
    CITE_REF_RE,
    ReferenceIntegrityError,
    ReferenceStore,
    ReferenceStoreError,
    build_index,
    check_corpus,
    pin_manifest,
    rrf_merge,
)


@pytest.fixture()
def corpus(tmp_path):
    d = tmp_path / "reference"
    shutil.copytree(rs.DEFAULT_REF_DIR, d)
    return d


@pytest.fixture()
def store(corpus, tmp_path):
    build_index(corpus, tmp_path / "ref.sqlite")
    s = ReferenceStore(tmp_path / "ref.sqlite")
    yield s
    s.close()


def test_repo_corpus_is_pinned_and_sourced():
    man = check_corpus(rs.DEFAULT_REF_DIR)  # every file matches MANIFEST.json
    assert len(man["files"]) >= 8
    for name in man["files"]:
        chunks = rs.parse_doc(rs.DEFAULT_REF_DIR / name)
        assert all(c.source_url.startswith("https://") and c.accessed for c in chunks)


def test_chunks_are_sections_with_ref_ids(store):
    hit = store.get("ref:fintrac-lctr#deadline-and-record-keeping")
    assert "15 calendar days" in hit["text"] and hit["label"] == "trusted"
    assert hit["source_url"].startswith("https://fintrac-canafe.canada.ca/")
    assert hit["accessed"] == "2026-12-28"
    assert store.resolve("ref:amlworld-typologies#cycle")
    assert not store.resolve("ref:fintrac-lctr#made-up")


@pytest.mark.parametrize(
    "query,expected",
    [
        ("smurfing", "ref:fintrac-24-hour-rule#which-reports-use-it"),
        ("round-tripping", "ref:amlworld-typologies#cycle"),
        ("bitcoin deadline", "ref:fintrac-lvctr#deadline"),
        ("tipping off the customer", "ref:fintrac-str#no-tipping-off-pcmltfa-s-8"),
        ("15 calendar days cash", "ref:fintrac-lctr#deadline-and-record-keeping"),
        ("funnel account", "ref:amlworld-typologies#fan-in"),
    ],
)
def test_synonyms_find_the_right_section(store, query, expected):
    refs = [r["ref"] for r in store.search(query, limit=5)["results"]]
    assert expected in refs, refs


def test_synonym_expansion_is_needed(store):
    """'smurfing' is not in the corpus: without the synonym table it finds nothing."""
    assert store.search("smurfing", expand=False)["results"] == []
    assert "structuring" in store.expand("smurfing")


def test_fts_syntax_in_queries_is_harmless(store):
    for q in ['"', "NOT", "NEAR(a b)", "text:cash*", ")(", ""]:
        store.search(q)


def test_citation_check(store):
    res = store.check_citations(
        "Per ref:fintrac-lctr#threshold and ref:fintrac-lctr#nope, see [tx:4] and "
        "ref:fintrac-str#threshold."
    )
    assert res == {
        "resolved": ["ref:fintrac-lctr#threshold", "ref:fintrac-str#threshold"],
        "unknown": ["ref:fintrac-lctr#nope"],
    }
    assert CITE_REF_RE.fullmatch("ref:fintrac-24-hour-rule#window-definition")


def test_index_is_read_only(store, tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        store.con.execute("DELETE FROM chunks")
    with pytest.raises(sqlite3.OperationalError):
        store.con.execute(
            "INSERT INTO chunks_fts(heading, text, title, ref) VALUES ('a','b','c','d')"
        )
    assert (tmp_path / "ref.sqlite").stat().st_mode & 0o222 == 0


def test_changed_or_unpinned_files_refuse_the_build(corpus, tmp_path):
    p = corpus / "fintrac-lctr.md"
    p.write_text(p.read_text().replace("$10,000", "$100,000"))
    with pytest.raises(ReferenceIntegrityError, match="changed"):
        build_index(corpus, tmp_path / "x.sqlite")
    pin_manifest(corpus, "alice")
    (corpus / "planted.md").write_text(
        "---\nid: planted\ntitle: t\nsource_url: u\naccessed: a\n---\n## x\ny\n"
    )
    with pytest.raises(ReferenceIntegrityError, match="unpinned"):
        build_index(corpus, tmp_path / "x.sqlite")
    (corpus / "planted.md").unlink()
    (corpus / "fintrac-str.md").unlink()
    with pytest.raises(ReferenceIntegrityError, match="missing"):
        build_index(corpus, tmp_path / "x.sqlite")


def test_verify_catches_a_file_changed_after_the_build(store, corpus):
    assert store.verify(corpus)["ok"]
    p = corpus / "fintrac-str.md"
    p.write_text(p.read_text() + "\n")
    with pytest.raises(ReferenceIntegrityError):
        store.verify(corpus)


def test_agents_cannot_pin(corpus):
    with pytest.raises(ReferenceStoreError):
        pin_manifest(corpus, "case_lead:case-7")


def test_malformed_docs_are_refused(tmp_path):
    p = tmp_path / "bad.md"
    p.write_text("no front matter")
    with pytest.raises(ReferenceIntegrityError):
        rs.parse_doc(p)
    p.write_text("---\nid: other\ntitle: t\nsource_url: u\naccessed: a\n---\n## x\ny\n")
    with pytest.raises(ReferenceIntegrityError, match="stem"):
        rs.parse_doc(p)


def test_rrf_merge():
    assert rrf_merge([["a", "b", "c"], ["c", "a"]]) == ["a", "c", "b"]
    assert rrf_merge([[], ["x"]]) == ["x"]


def test_embedding_hook_is_fused(store):
    def vec(query, k):
        return ["ref:amlworld-typologies#random", "ref:not-real#x"]

    s2 = ReferenceStore(store.path, vector_search=vec)
    try:
        refs = [r["ref"] for r in s2.search("cycle", limit=5)["results"]]
        assert "ref:amlworld-typologies#random" in refs and "ref:not-real#x" not in refs
    finally:
        s2.close()


def test_missing_index(tmp_path):
    with pytest.raises(ReferenceStoreError) as e:
        ReferenceStore(tmp_path / "none.sqlite")
    assert e.value.code == "no_index"
