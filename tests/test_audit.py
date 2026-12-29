import json
import multiprocessing as mp

import pytest

from aml_triage.core.audit import (
    GENESIS_HASH,
    AuditError,
    AuditLog,
    canonical_json,
    digest,
    record_hash,
    tool_call_event,
    verify,
)


def _event(i):
    return tool_call_event(
        case_id="case-7",
        agent_id="analyst",
        chain=["case_lead", "analyst"],
        tool="account_summary",
        args={"account": f"B1:A{i}"},
        decision="allow" if i % 2 else "deny",
        policy_reasons=["policy0"],
        result={"rows": i} if i % 2 else None,
    )


@pytest.fixture
def log_path(tmp_path):
    path = tmp_path / "audit" / "case.audit.jsonl"
    log = AuditLog(path)
    for i in range(1, 6):
        log.append(_event(i))
    return path


def lines(path):
    return path.read_text().splitlines(keepends=True)


def write(path, ls):
    path.write_text("".join(ls))


# ---------------------------------------------------------------- happy path


def test_append_and_verify(log_path):
    recs = [json.loads(x) for x in lines(log_path)]
    assert [r["seq"] for r in recs] == [1, 2, 3, 4, 5]
    assert recs[0]["prev_hash"] == GENESIS_HASH
    for a, b in zip(recs, recs[1:], strict=False):
        assert b["prev_hash"] == a["hash"]
    for r in recs:
        assert record_hash(r) == r["hash"] and r["ts"].endswith("Z")
    res = verify(log_path)
    assert res.ok and res.n == 5 and res.first_bad_seq is None and res.reason is None


def test_append_returns_hash_and_head(log_path):
    log = AuditLog(log_path)
    h = log.append({"type": "note", "text": "x"})
    assert log.head() == (6, h)
    assert json.loads(lines(log_path)[-1])["hash"] == h


def test_empty_log(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl")
    assert log.head() == (0, GENESIS_HASH)
    assert verify(tmp_path / "a.jsonl").ok


def test_reserved_and_non_json_rejected(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl")
    with pytest.raises(ValueError):
        log.append({"seq": 99})
    with pytest.raises(TypeError):
        log.append({"type": "x", "obj": object()})
    with pytest.raises(ValueError):
        log.append({"type": "x", "v": float("nan")})
    assert verify(tmp_path / "a.jsonl").n == 0


def test_tool_call_event_stores_digests_not_raw(log_path):
    rec = json.loads(lines(log_path)[0])
    assert rec["type"] == "tool_call" and rec["decision"] == "allow"
    assert rec["args_digest"] == digest({"account": "B1:A1"})
    assert "B1:A1" not in lines(log_path)[0]
    assert json.loads(lines(log_path)[1])["result_digest"] is None
    with pytest.raises(ValueError):
        tool_call_event(case_id="c", agent_id="a", chain=[], tool="t", args={}, decision="maybe")


def test_digest_keyed_and_canonical():
    assert digest({"b": 1, "a": 2}) == digest({"a": 2, "b": 1})
    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    k1, k2 = digest("B1:A1", key=b"k1"), digest("B1:A1", key=b"k2")
    assert k1.startswith("hmac-sha256:") and k1 != k2 != digest("B1:A1")


# ---------------------------------------------------------------- tampering


def test_detects_edited_line(log_path):
    ls = lines(log_path)
    rec = json.loads(ls[2])
    rec["decision"] = "allow" if rec["decision"] == "deny" else "deny"
    ls[2] = canonical_json(rec) + "\n"
    write(log_path, ls)
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 3 and res.n == 2 and "edited" in res.reason


def test_detects_edited_line_with_recomputed_hash(log_path):
    """An attacker who recomputes the edited record's own hash still breaks the next link."""
    ls = lines(log_path)
    rec = json.loads(ls[2])
    rec["tool"] = "close_alert"
    rec["hash"] = record_hash(rec)
    ls[2] = canonical_json(rec) + "\n"
    write(log_path, ls)
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 4 and res.n == 3


def test_detects_deleted_line(log_path):
    ls = lines(log_path)
    del ls[1]
    write(log_path, ls)
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 2 and res.n == 1


def test_detects_reordered_lines(log_path):
    ls = lines(log_path)
    ls[1], ls[3] = ls[3], ls[1]
    write(log_path, ls)
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 2


def test_detects_inserted_line(log_path):
    """A forged record with a valid own hash, correct seq and the right prev_hash for its
    position still breaks the link to the record after it."""
    ls = lines(log_path)
    prev = json.loads(ls[1])
    forged = {"type": "note", "seq": 3, "ts": prev["ts"], "prev_hash": prev["hash"]}
    forged["hash"] = record_hash(forged)
    ls.insert(2, canonical_json(forged) + "\n")
    write(log_path, ls)
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 4


def test_detects_inserted_line_naive(log_path):
    ls = lines(log_path)
    ls.insert(0, ls[0])  # duplicate the first record
    write(log_path, ls)
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 2


def test_detects_truncation_with_expected_head(log_path):
    head_seq, head = AuditLog(log_path).head()
    write(log_path, lines(log_path)[:-2])
    assert verify(log_path).ok  # a shorter chain alone is still valid ...
    res = verify(log_path, expected_head=head)  # ... but not against the saved head
    assert not res.ok and res.n == 3 and "truncated" in res.reason


def test_anchored_head_allows_later_records_but_not_truncation(log_path):
    head_seq, head = AuditLog(log_path).head()
    AuditLog(log_path).append({"type": "graph_step", "node": "finalize"})  # after the anchor
    assert not verify(log_path, expected_head=head).ok  # old rule: head must be the last record
    assert verify(log_path, expected_head=head, head_seq=head_seq).ok  # anchor at its seq
    write(log_path, lines(log_path)[: head_seq - 1])  # cut the anchored record off
    res = verify(log_path, expected_head=head, head_seq=head_seq)
    assert not res.ok and "truncated" in res.reason


def test_anchored_head_detects_a_changed_anchor_record(log_path):
    head_seq, _ = AuditLog(log_path).head()
    res = verify(log_path, expected_head="0" * 64, head_seq=head_seq)
    assert not res.ok and "anchored head" in res.reason


def test_detects_torn_and_garbage_lines(log_path):
    data = log_path.read_bytes()
    log_path.write_bytes(data[:-10])
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 5
    with pytest.raises(AuditError):
        AuditLog(log_path).append({"type": "x"})
    log_path.write_bytes(data + b"not json\n")
    res = verify(log_path)
    assert not res.ok and res.first_bad_seq == 6 and res.n == 5


def test_append_refuses_after_tampered_tail(log_path):
    ls = lines(log_path)
    rec = json.loads(ls[-1])
    rec["tool"] = "x"
    ls[-1] = canonical_json(rec) + "\n"
    write(log_path, ls)
    with pytest.raises(AuditError):
        AuditLog(log_path).append({"type": "x"})


# ---------------------------------------------------------------- concurrency


def _writer(path, k, n):
    log = AuditLog(path)
    for i in range(n):
        log.append({"type": "note", "writer": k, "i": i})


def test_multiple_processes_keep_chain_valid(tmp_path):
    path = tmp_path / "shared.jsonl"
    AuditLog(path)
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(path, k, 15)) for k in range(3)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    res = verify(path)
    assert res.ok and res.n == 45


# ---- default digest key -------------------------------------------------------------------------


def test_digest_key_is_created_private_and_reused(tmp_path):
    from aml_triage.core.audit import AuditError, digest, load_or_create_digest_key

    path = tmp_path / "keys" / "audit_digest.key"
    k = load_or_create_digest_key(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(k) == 64 and bytes.fromhex(k.decode())  # 32 random bytes, hex
    assert load_or_create_digest_key(path) == k
    assert load_or_create_digest_key(tmp_path / "other.key") != k
    assert digest({"account": "1:A"}, key=k).startswith("hmac-sha256:")
    path.chmod(0o644)
    with pytest.raises(AuditError, match="private"):
        load_or_create_digest_key(path)
    empty = tmp_path / "empty.key"
    empty.write_text("")
    empty.chmod(0o600)
    with pytest.raises(AuditError, match="empty"):
        load_or_create_digest_key(empty)
