"""Per-case HKDF digest keys (finding 9), crypto-erasure salts, and key/revocation events."""

import stat

import pytest

from aml_triage.core.audit import (
    CASE_DIGEST_SCHEME,
    CASE_DIGEST_SCHEME_SALTED,
    AuditError,
    AuditLog,
    case_digest_key,
    digest,
    erase_case_salt,
    hkdf_sha256,
    key_registered_event,
    load_or_create_case_salt,
    revocation_event,
    tool_call_event,
    verify,
)

MASTER = b"0123456789abcdef" * 4
ARGS = {"account": "B1:A1"}


def _ev(case_id, **kw):
    return tool_call_event(
        case_id=case_id,
        agent_id="analyst",
        chain=["case_lead", "analyst"],
        tool="account_summary",
        args=ARGS,
        decision="allow",
        result={"rows": 3},
        digest_key=MASTER,
        **kw,
    )


@pytest.mark.parametrize(
    "ikm,salt,info,n,okm",
    [  # RFC 5869 appendix A, test cases 1 and 3
        (
            "0b" * 22,
            "000102030405060708090a0b0c",
            "f0f1f2f3f4f5f6f7f8f9",
            42,
            "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865",
        ),
        (
            "0b" * 22,
            "",
            "",
            42,
            "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8",
        ),
    ],
)
def test_hkdf_rfc5869_vectors(ikm, salt, info, n, okm):
    out = hkdf_sha256(
        bytes.fromhex(ikm), salt=bytes.fromhex(salt), info=bytes.fromhex(info), length=n
    )
    assert out.hex() == okm


def test_case_keys_differ_and_are_deterministic():
    a, b = case_digest_key(MASTER, "case-7"), case_digest_key(MASTER, "case-8")
    assert a != b and a != MASTER and len(a) == 32
    assert case_digest_key(MASTER, "case-7") == a
    assert case_digest_key(b"other-master", "case-7") != a
    assert case_digest_key(MASTER, "case-7", salt=b"s1") != a
    with pytest.raises(ValueError):
        case_digest_key(MASTER, "")


def test_per_case_digests_are_unlinkable_across_cases():
    e7, e8 = _ev("case-7", per_case_digest=True), _ev("case-8", per_case_digest=True)
    assert e7["args_digest"] != e8["args_digest"]
    assert e7["result_digest"] != e8["result_digest"]
    assert e7["digest_scheme"] == e8["digest_scheme"] == CASE_DIGEST_SCHEME
    assert e7["args_digest"].startswith("hmac-sha256:")
    assert e7["args_digest"] == digest(ARGS, key=case_digest_key(MASTER, "case-7"))


def test_default_is_unchanged():
    e7, e8 = _ev("case-7"), _ev("case-8")
    assert "digest_scheme" not in e7
    assert e7["args_digest"] == e8["args_digest"] == digest(ARGS, key=MASTER)


def test_per_case_needs_a_key_and_salt_needs_per_case():
    with pytest.raises(ValueError):
        tool_call_event(
            case_id="c",
            agent_id="a",
            chain=["a"],
            tool="t",
            args={},
            decision="deny",
            per_case_digest=True,
        )
    with pytest.raises(ValueError):
        _ev("case-7", case_salt=b"x")


def test_precomputed_case_key_via_extra():
    k = case_digest_key(MASTER, "case-7")
    e = tool_call_event(
        case_id="case-7",
        agent_id="a",
        chain=["a"],
        tool="t",
        args=ARGS,
        decision="deny",
        digest_key=k,
        digest_scheme=CASE_DIGEST_SCHEME,
    )
    assert e["args_digest"] == _ev("case-7", per_case_digest=True)["args_digest"]


def test_salted_case_keys_and_crypto_erasure(tmp_path):
    s7 = load_or_create_case_salt("case-7", tmp_path)
    assert load_or_create_case_salt("case-7", tmp_path) == s7
    assert load_or_create_case_salt("case-8", tmp_path) != s7
    path = tmp_path / "case_salts" / "case-7.salt"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    e = _ev("case-7", per_case_digest=True, case_salt=s7)
    assert e["digest_scheme"] == CASE_DIGEST_SCHEME_SALTED
    assert e["args_digest"] != _ev("case-7", per_case_digest=True)["args_digest"]
    # the chain verifies with these events
    log = AuditLog(tmp_path / "a.jsonl")
    log.append(e)
    assert erase_case_salt("case-7", tmp_path) and not path.exists()
    assert not erase_case_salt("case-7", tmp_path)
    # a new salt gives a new key: the old digest can no longer be reproduced
    s7b = load_or_create_case_salt("case-7", tmp_path)
    assert _ev("case-7", per_case_digest=True, case_salt=s7b)["args_digest"] != e["args_digest"]
    assert verify(log.path).ok


def test_case_salt_with_odd_case_ids_and_perms(tmp_path):
    load_or_create_case_salt("bank/1:case 7", tmp_path)
    assert len(list((tmp_path / "case_salts").iterdir())) == 1
    p = tmp_path / "case_salts" / "case-9.salt"
    load_or_create_case_salt("case-9", tmp_path)
    p.chmod(0o644)
    with pytest.raises(AuditError):
        load_or_create_case_salt("case-9", tmp_path)


def test_key_and_revocation_events(tmp_path):
    e = key_registered_event(
        case_id="case-7",
        agent_id="case_lead",
        public_key="ed25519/ab",
        run_id="run-1",
        role="case_lead",
    )
    assert e["type"] == "key_registered" and len(e["fingerprint"]) == 16
    r = revocation_event(
        {
            "kind": "agent",
            "case_id": "case-7",
            "agent_id": "analyst",
            "at": "2026-12-14T12:00:00Z",
            "reason": "tainted",
            "_at": object(),
        }
    )
    assert r == {
        "type": "revocation",
        "kind": "agent",
        "case_id": "case-7",
        "agent_id": "analyst",
        "at": "2026-12-14T12:00:00Z",
        "reason": "tainted",
    }
    with pytest.raises(ValueError):
        key_registered_event(case_id="c", agent_id="a", public_key="k", run_id="r", seq=1)
    log = AuditLog(tmp_path / "a.jsonl")
    log.append(e)
    log.append(r)
    assert verify(log.path).ok
