"""Identity upgrades: root keyring + rotation, ephemeral per-run agent keys, per-case revocation,
Transaction-Token-shaped facts, and backward compatibility of the existing API."""

import json
import os
import stat
from datetime import UTC, datetime, timedelta

import biscuit_auth as ba
import pytest

from aml_triage.core import identity
from aml_triage.core.identity import (
    AgentKeyring,
    AttenuationError,
    Authority,
    AuthzError,
    IdentityError,
    KeyFileError,
    Principal,
    RevocationList,
)

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
TOOLS = ["account_summary", "list_transactions", "save_draft"]
ACCOUNTS = ["B1:A1", "B2:A2"]


def mint(auth, case="case-7", agent="case_lead", now=NOW, **kw):
    kw.setdefault("role", "case_lead")
    return auth.mint_case_token(case, agent, TOOLS, ACCOUNTS, ttl=timedelta(hours=1), now=now, **kw)


def ok(auth, token, now=NOW, **kw):
    kw.setdefault("tool", "account_summary")
    kw.setdefault("account", "B1:A1")
    return auth.verify(token, now=now, **kw)


def reason(auth, token, now=NOW, **kw):
    with pytest.raises(AuthzError) as ei:
        ok(auth, token, now=now, **kw)
    return ei.value.reason


def kid_of(token):
    return ba.UnverifiedBiscuit.from_base64(token).root_key_id()


# ---------------------------------------------------------------- backward compatibility


def test_legacy_key_dir_is_unchanged(tmp_path):
    auth = Authority(tmp_path)
    tok = mint(auth)
    assert not (tmp_path / "keyring.json").exists()
    assert kid_of(tok) is None  # no root key id until the first rotation
    p = ok(auth, tok)
    assert p.root_kid is None and p.revocation_ids[-1] == p.token_id
    assert (tmp_path / "root.pub").read_text().strip() == auth.public_key
    # the old verify-only path still works
    ro = Authority.from_public_key(auth.public_key, auth.agent_public_keys)
    assert ok(ro, tok).agent_id == "case_lead"


def test_principal_old_positional_construction_still_works():
    p = Principal("a", "c", frozenset({"t"}), None, False, NOW, ("a",), (), "tid", "case_lead")
    assert p.txn is None and p.revocation_ids == () and p.root_kid is None


def test_old_call_shapes(tmp_path):
    auth = Authority(tmp_path, require_signed_hops=True)
    lead = auth.agent_key("case_lead")
    root = auth.mint_case_token("case-7", "case_lead", TOOLS, ACCOUNTS, timedelta(hours=1), now=NOW)
    hop = identity.attenuate(
        root,
        "analyst",
        tools={"account_summary"},
        signer=lead,
        role="transaction_analyst",
        now=NOW,
        authority=auth,
    )
    p = identity.verify(hop, tool="account_summary", account="B1:A1", now=NOW, authority=auth)
    assert p.role == "transaction_analyst" and p.hop_signed == (True,)
    assert auth.inspect(hop).chain == ("case_lead", "analyst")
    # a second process loads the same on-disk agent key
    assert Authority(tmp_path).agent_key("case_lead").public_key == lead.public_key


# ---------------------------------------------------------------- root key rotation


def test_rotation_old_tokens_verify_new_tokens_carry_kid(tmp_path):
    auth = Authority(tmp_path)
    old = mint(auth)
    old_pub = auth.public_key
    kid = auth.rotate_root_key(now=NOW, grace=timedelta(hours=2))
    assert kid == 1 and auth.active_kid == 1
    new = mint(auth)
    assert kid_of(new) == 1 and auth.public_key != old_pub
    assert ok(auth, old).root_kid == 0 and ok(auth, new).root_kid == 1
    ring = json.loads((tmp_path / "keyring.json").read_text())
    by_kid = {e["kid"]: e for e in ring["keys"]}
    assert by_kid[0]["status"] == "verify_only" and by_kid[0]["public_key"] == old_pub
    assert by_kid[1]["status"] == "active"
    assert (tmp_path / "root-1.key").stat().st_mode & 0o077 == 0
    assert (tmp_path / "root.pub").read_text().strip() == auth.public_key
    # another process picks up the keyring and mints with the new key
    other = Authority(tmp_path)
    assert kid_of(mint(other)) == 1
    assert ok(other, old).agent_id == "case_lead"


def test_rotated_out_key_stops_after_grace(tmp_path):
    auth = Authority(tmp_path)
    old = mint(auth)
    auth.rotate_root_key(now=NOW, grace=timedelta(minutes=30))
    ok(auth, old, now=NOW + timedelta(minutes=29))
    assert reason(auth, old, now=NOW + timedelta(minutes=31)) == "key_retired"


def test_retire_takes_effect_in_a_running_verifier(tmp_path):
    auth = Authority(tmp_path)
    old = mint(auth)
    auth.rotate_root_key(now=NOW)
    gateway = Authority(tmp_path)  # started before the retirement
    ok(gateway, old)
    auth.retire_root_key(0)
    assert reason(gateway, old) == "key_retired"
    assert reason(auth, old) == "key_retired"
    with pytest.raises(IdentityError):
        auth.retire_root_key(1)  # the active key
    with pytest.raises(IdentityError):
        auth.retire_root_key(9)


def test_kid_hint_cannot_redirect_verification(tmp_path):
    auth = Authority(tmp_path)
    auth.rotate_root_key(now=NOW)
    attacker = ba.KeyPair()
    for kid, want in ((1, "bad_signature"), (0, "bad_signature"), (7, "unknown_key")):
        b = ba.BiscuitBuilder()
        b.add_fact(ba.Fact('case("case-7")'))
        b.set_root_key_id(kid)
        assert reason(auth, b.build(attacker.private_key).to_base64()) == want


def test_second_rotation_and_verify_only_keyring(tmp_path):
    auth = Authority(tmp_path)
    t0 = mint(auth)
    auth.rotate_root_key(now=NOW)
    t1 = mint(auth)
    assert auth.rotate_root_key(now=NOW) == 2
    t2 = mint(auth)
    assert [k.status for k in auth.root_keys] == ["verify_only", "verify_only", "active"]
    ro = Authority.from_keyring(tmp_path / "keyring.json")
    assert [ok(ro, t).root_kid for t in (t0, t1, t2)] == [0, 1, 2]
    with pytest.raises(IdentityError):
        mint(ro)
    with pytest.raises(IdentityError):
        ro.rotate_root_key()
    # attenuating with the verify-only authority works across kids
    hop = identity.attenuate(t0, "case_lead", tools={"account_summary"}, now=NOW, authority=ro)
    assert ok(auth, hop).tools == frozenset({"account_summary"})


def test_in_memory_rotation():
    auth = Authority.ephemeral()
    old = mint(auth)
    assert auth.rotate_root_key(now=NOW) == 1
    assert ok(auth, old).root_kid == 0 and ok(auth, mint(auth)).root_kid == 1


def test_writable_keyring_refused(tmp_path):
    Authority(tmp_path).rotate_root_key(now=NOW)
    os.chmod(tmp_path / "keyring.json", 0o666)
    with pytest.raises(KeyFileError):
        Authority(tmp_path)


# ---------------------------------------------------------------- ephemeral agent keys


@pytest.fixture
def case_dir(tmp_path):
    d = tmp_path / "cases" / "case-7"
    d.mkdir(parents=True)
    return d


def test_run_keys_are_ephemeral_and_registered(tmp_path, case_dir):
    keydir = tmp_path / "keys"
    orch = Authority(keydir, require_signed_hops=True)
    ring = AgentKeyring(case_dir / "keyring.json")
    gateway = Authority(keydir, require_signed_hops=True, agent_keyring=ring.path)
    root = mint(orch)
    with orch.run_keys("run-1", keyring=ring) as rk:
        lead = rk.agent_key("case_lead")
        assert lead.run_id == "run-1" and rk.agent_key("case_lead") is lead
        assert orch.agent_key("case_lead") is lead  # existing callers get the run key
        hop = orch.attenuate(
            root,
            "analyst",
            tools={"account_summary"},
            signer=lead,
            role="transaction_analyst",
            now=NOW,
        )
        assert ok(orch, hop).role == "transaction_analyst"
        assert ok(gateway, hop).hop_signed == (True,)
        entries = ring.entries()
        assert [e["agent_id"] for e in entries] == ["case_lead"]
        assert entries[0]["public_key"] == lead.public_key and entries[0]["ended_at"] is None
    # nothing private was written: no agent key files, no private key in the keyring
    assert not (keydir / "agents").exists()
    raw = ring.path.read_text()
    assert str(lead.keypair.private_key) not in raw
    assert stat.S_IMODE(ring.path.stat().st_mode) == 0o600
    # after the run the key is gone: hops it signed fail, in both processes
    assert ring.entries()[0]["ended_at"]
    assert reason(orch, hop) == "bad_hop_signature"
    assert reason(gateway, hop) == "bad_hop_signature"
    with pytest.raises(IdentityError):
        rk.agent_key("case_lead")


def test_keyring_agents_cannot_fall_back_to_long_lived_keys(tmp_path, case_dir):
    keydir = tmp_path / "keys"
    disk = Authority(keydir)
    disk_lead = disk.agent_key("case_lead")  # long-lived key on disk
    root = mint(disk)
    ring = AgentKeyring(case_dir / "keyring.json")
    orch = Authority(keydir)
    gateway = Authority(keydir, agent_keyring=ring)
    stale = disk.attenuate(root, "analyst", tools={"account_summary"}, signer=disk_lead, now=NOW)
    with orch.run_keys("run-1", keyring=ring) as rk:
        rk.agent_key("case_lead")
        assert reason(gateway, stale) == "bad_hop_signature"  # run active: only the run key
    assert reason(gateway, stale) == "bad_hop_signature"  # run ended: no key at all
    # an Authority without the keyring still accepts the on-disk key (old behaviour)
    assert ok(Authority(keydir), stale).hop_signed == (True,)


def test_two_runs_get_different_keys(case_dir):
    auth = Authority.ephemeral(require_signed_hops=True)
    ring = AgentKeyring(case_dir / "keyring.json")
    with auth.run_keys("run-1", keyring=ring) as r1:
        k1 = r1.agent_key("case_lead").public_key
    with auth.run_keys("run-2", keyring=ring) as r2:
        k2 = r2.agent_key("case_lead").public_key
        pubs, listed = ring.snapshot()
        assert k1 != k2 and pubs == {"case_lead": k2} and listed == {"case_lead"}
        assert auth.agent_public_keys["case_lead"] == k2
    assert ring.snapshot()[0] == {}


def test_ephemeral_key_without_keyring():
    auth = Authority.ephemeral(require_signed_hops=True)
    key = auth.ephemeral_agent_key("case_lead")
    hop = auth.attenuate(mint(auth), "analyst", tools={"account_summary"}, signer=key, now=NOW)
    assert ok(auth, hop).agent_id == "analyst"
    auth.discard_agent_key("case_lead")
    assert reason(auth, hop) == "bad_hop_signature"


# ---------------------------------------------------------------- revocation


@pytest.fixture
def tree():
    auth = Authority.ephemeral(require_signed_hops=True)
    lead = auth.agent_key("case_lead")
    root = mint(auth)
    a = auth.attenuate(root, "analyst", tools={"account_summary"}, signer=lead, now=NOW)
    analyst = auth.agent_key("analyst")
    a2 = auth.attenuate(a, "analyst", ttl=timedelta(minutes=5), signer=analyst, now=NOW)
    b = auth.attenuate(root, "writer", tools={"save_draft"}, signer=lead, now=NOW)
    return auth, root, a, a2, b


def test_revoke_a_hop_revokes_it_and_its_descendants(tree, case_dir):
    auth, root, a, a2, b = tree
    rl = RevocationList(case_dir / "revoked.jsonl")
    ok(auth, a, revocations=rl)  # nothing revoked yet (and the file does not exist)
    rl.revoke_token("case-7", auth.inspect(a).token_id, reason="node ended")
    assert reason(auth, a, revocations=rl) == "revoked"
    assert reason(auth, a2, revocations=rl) == "revoked"
    ok(auth, root, revocations=rl)
    ok(auth, b, revocations=rl, tool="save_draft", account=None)
    assert stat.S_IMODE(rl.path.stat().st_mode) == 0o600


def test_revoke_the_root_revokes_the_tree(tree, case_dir):
    auth, root, a, a2, b = tree
    rl = RevocationList(case_dir / "revoked.jsonl")
    rl.revoke_token("case-7", auth.inspect(root).token_id)
    gw = Authority.from_public_key(auth.public_key, auth.agent_public_keys, revocations=rl.path)
    for t in (root, a, a2):
        assert reason(gw, t) == "revoked"
    assert reason(gw, b, tool="save_draft", account=None) == "revoked"


def test_revoke_an_agent(tree, case_dir):
    auth, root, a, a2, b = tree
    rl = RevocationList(case_dir / "revoked.jsonl")
    rl.revoke_agent("case-7", "analyst", reason="tainted")
    assert reason(auth, a, revocations=rl) == "revoked"
    assert reason(auth, a2, revocations=rl) == "revoked"
    ok(auth, root, revocations=rl)
    ok(auth, b, revocations=rl, tool="save_draft", account=None)


def test_revoke_the_case_only_hits_earlier_tokens(case_dir):
    auth = Authority.ephemeral()
    rl = RevocationList(case_dir / "revoked.jsonl")
    before = mint(auth)
    rl.revoke_case("case-7", reason="taint: stop", now=NOW + timedelta(seconds=1))
    after = mint(auth, now=NOW + timedelta(seconds=2))
    other_case = mint(auth, case="case-8")
    later = NOW + timedelta(seconds=3)
    assert reason(auth, before, now=later, revocations=rl) == "revoked"
    ok(auth, after, now=later, revocations=rl)
    ok(auth, other_case, now=later, revocations=rl)


def test_entries_for_other_cases_are_ignored(tree, case_dir):
    auth, root, *_ = tree
    rl = RevocationList(case_dir / "revoked.jsonl")
    rl.revoke_token("case-8", auth.inspect(root).token_id)
    rl.revoke_agent("case-8", "case_lead")
    ok(auth, root, revocations=rl)


def test_authority_level_revocations_and_running_reload(tree, case_dir):
    auth, root, a, *_ = tree
    path = case_dir / "revoked.jsonl"
    gw = Authority.from_public_key(auth.public_key, auth.agent_public_keys, revocations=path)
    ok(gw, a)
    RevocationList(path).revoke_agent("case-7", "analyst")  # another process writes
    assert reason(gw, a) == "revoked"
    # the module-level verify passes it through too
    with pytest.raises(AuthzError) as ei:
        identity.verify(
            a, tool="account_summary", account=None, now=NOW, authority=auth, revocations=path
        )
    assert ei.value.reason == "revoked"


def test_corrupt_revocation_list_fails_closed(tree, case_dir):
    auth, root, *_ = tree
    path = case_dir / "revoked.jsonl"
    path.write_text("{not json\n")
    assert reason(auth, root, revocations=path) == "revocation_unavailable"
    path.write_text('{"kind": "bogus", "case_id": "case-7"}\n')
    assert reason(auth, root, revocations=path) == "revocation_unavailable"


def test_attenuating_a_revoked_token_fails(tree, case_dir):
    auth, root, *_ = tree
    rl = RevocationList(case_dir / "revoked.jsonl")
    rl.revoke_token("case-7", auth.inspect(root).token_id)
    auth.revocations = rl
    with pytest.raises(AuthzError) as ei:
        auth.attenuate(root, "case_lead", tools={"account_summary"}, now=NOW)
    assert ei.value.reason == "revoked"


def test_revocation_input_validation(case_dir):
    rl = RevocationList(case_dir / "revoked.jsonl")
    with pytest.raises(ValueError):
        rl.revoke_token("case-7", "not-hex")
    with pytest.raises(ValueError):
        rl.revoke_agent("case 7", "analyst")


# ---------------------------------------------------------------- Transaction-Token facts


TXN = dict(
    txn="run-20261214-01",
    purpose="aml_investigation",
    requesting_workload="orchestrator",
    audience="aml-triage",
    request_context={"trigger": "alert", "alert_tx": "ab12cd34"},
    transaction_context={"alert_id": 17},
)


def test_txn_facts_round_trip():
    auth = Authority.ephemeral()
    tok = mint(auth, **TXN)
    p = ok(auth, tok)
    assert p.txn == "run-20261214-01" and p.purpose == "aml_investigation"
    assert p.requesting_workload == "orchestrator" and p.audience == "aml-triage"
    assert dict(p.request_context) == {"trigger": "alert", "alert_tx": "ab12cd34"}
    assert dict(p.transaction_context) == {"alert_id": "17"}
    assert p.issued_at == NOW
    claims = p.txn_token_claims()
    assert claims == {
        "txn": "run-20261214-01",
        "sub": "case-7",
        "scope": "aml_investigation",
        "req_wl": "orchestrator",
        "aud": "aml-triage",
        "iat": int(NOW.timestamp()),
        "exp": int((NOW + timedelta(hours=1)).timestamp()),
        "rctx": {"alert_tx": "ab12cd34", "trigger": "alert"},
        "tctx": {"alert_id": "17"},
    }
    json.dumps(claims)


def test_txn_facts_survive_hops_and_cannot_be_overridden():
    kp = ba.KeyPair()
    auth = Authority(_keypair=kp)
    tok = mint(auth, **TXN)
    hop = auth.attenuate(tok, "case_lead", tools={"account_summary"}, now=NOW)
    assert ok(auth, hop).txn == "run-20261214-01"
    b = ba.BlockBuilder(None)
    b.add_fact(ba.Fact("holder(1, {a})", {"a": "case_lead"}))
    b.add_fact(ba.Fact('hop_tool("account_summary")'))
    b.add_fact(ba.Fact("hop_expires({e})", {"e": NOW + timedelta(hours=1)}))
    b.add_fact(ba.Fact("hop_read_only(false)"))
    b.add_fact(ba.Fact('txn("forged")'))
    b.add_fact(ba.Fact('scope("other")'))
    forged = ba.Biscuit.from_base64(tok, kp.public_key).append(b).to_base64()
    p = ok(auth, forged)
    assert p.txn == "run-20261214-01" and p.purpose == "aml_investigation"


def test_verify_binds_txn():
    auth = Authority.ephemeral()
    tok = mint(auth, **TXN)
    ok(auth, tok, txn="run-20261214-01")
    assert reason(auth, tok, txn="run-other") == "txn_mismatch"
    assert reason(auth, mint(auth), txn="run-20261214-01") == "txn_mismatch"


def test_duplicate_txn_fact_is_malformed():
    kp = ba.KeyPair()
    auth = Authority(_keypair=kp)
    b = ba.BiscuitBuilder()
    b.add_fact(ba.Fact('case("case-7")'))
    b.add_fact(ba.Fact('holder(0, "case_lead")'))
    b.add_fact(ba.Fact('tool("account_summary")'))
    b.add_fact(ba.Fact("expires({e})", {"e": NOW + timedelta(hours=1)}))
    b.add_fact(ba.Fact("read_only(false)"))
    b.add_fact(ba.Fact('txn("a")'))
    b.add_fact(ba.Fact('txn("b")'))
    assert reason(auth, b.build(kp.private_key).to_base64(), account=None) == "malformed"


def test_txn_values_are_checked():
    auth = Authority.ephemeral()
    with pytest.raises(ValueError):
        mint(auth, txn='run"1')
    with pytest.raises(ValueError):
        mint(auth, request_context={"bad key": "x"})


def test_tokens_without_txn_facts_still_get_iat():
    auth = Authority.ephemeral()
    p = ok(auth, mint(auth))
    assert p.issued_at == NOW and p.txn is None
    assert p.txn_token_claims() == {
        "sub": "case-7",
        "iat": int(NOW.timestamp()),
        "exp": int((NOW + timedelta(hours=1)).timestamp()),
    }


# ---------------------------------------------------------------- CLI


def test_cli_rotate_retire_revoke(tmp_path, capsys):
    kd = tmp_path / "keys"
    old = mint(Authority(kd))
    assert identity.main(["--key-dir", str(kd), "keys", "rotate", "--grace-hours", "1"]) == 0
    assert "active kid 1" in capsys.readouterr().out
    assert identity.main(["--key-dir", str(kd), "keys", "retire", "0"]) == 0
    assert reason(Authority(kd), old, now=datetime.now(UTC)) == "key_retired"
    rf = tmp_path / "revoked.jsonl"
    assert (
        identity.main(
            [
                "revoke",
                "agent",
                "--file",
                str(rf),
                "--case-id",
                "case-7",
                "--id",
                "analyst",
                "--reason",
                "test",
            ]
        )
        == 0
    )
    assert RevocationList(rf).entries()[0]["agent_id"] == "analyst"


def test_attenuation_error_still_raised_for_widening_after_rotation(tmp_path):
    auth = Authority(tmp_path)
    auth.rotate_root_key(now=NOW)
    with pytest.raises(AttenuationError):
        auth.attenuate(mint(auth), "case_lead", tools={"close_alert"}, now=NOW)


def test_purpose_is_written_as_the_drafts_scope_fact():
    kp = ba.KeyPair()
    auth = Authority(_keypair=kp)
    tok = mint(auth, scope="aml_investigation")
    src = ba.Biscuit.from_base64(tok, kp.public_key).block_source(0)
    assert 'scope("aml_investigation");' in src and "purp" not in src
    p = ok(auth, tok)
    assert p.purpose == p.scope == "aml_investigation"
    assert ok(auth, mint(auth, purpose="x", scope="x")).scope == "x"
    with pytest.raises(ValueError):
        mint(auth, purpose="x", scope="y")
