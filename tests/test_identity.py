import base64
import random
from datetime import UTC, datetime, timedelta

import biscuit_auth as ba
import pytest

from aml_triage.core import identity
from aml_triage.core.identity import (
    MAX_HOPS,
    AttenuationError,
    Authority,
    AuthzError,
)

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
TOOLS = ["account_summary", "list_transactions", "counterparties", "get_transaction", "save_draft"]
ACCOUNTS = ["B1:A1", "B2:A2", "B3:A3"]


@pytest.fixture
def auth():
    return Authority.ephemeral()


@pytest.fixture
def root(auth):
    return auth.mint_case_token(
        "case-7", "case_lead", TOOLS, ACCOUNTS, ttl=timedelta(hours=1), now=NOW
    )


def deny_reason(auth, token, **kw):
    kw.setdefault("now", NOW)
    with pytest.raises(AuthzError) as ei:
        auth.verify(token, **kw)
    return ei.value.reason


# ---------------------------------------------------------------- mint and verify


def test_root_token_verifies(auth, root):
    p = auth.verify(root, tool="account_summary", account="B1:A1", now=NOW)
    assert p.agent_id == "case_lead" and p.case_id == "case-7"
    assert p.tools == frozenset(TOOLS) and p.accounts == frozenset(ACCOUNTS)
    assert p.read_only is False and p.chain == ("case_lead",)
    assert p.expires_at == NOW + timedelta(hours=1)
    assert p.token_id


def test_tool_and_account_checks(auth, root):
    assert deny_reason(auth, root, tool="close_alert", account=None) == "tool_not_allowed"
    assert deny_reason(auth, root, tool="account_summary", account="B9:X") == "account_not_allowed"
    # account=None (a tool that names no account) is fine
    auth.verify(root, tool="get_transaction", account=None, now=NOW)


def test_accounts_none_means_any(auth):
    tok = auth.mint_case_token("case-7", "lead", ["account_summary"], None, now=NOW)
    p = auth.verify(tok, tool="account_summary", account="anything:1", now=NOW)
    assert p.accounts is None


def test_case_and_agent_binding(auth, root):
    assert deny_reason(auth, root, tool="account_summary", account=None, case_id="case-8") == (
        "case_mismatch"
    )
    assert deny_reason(auth, root, tool="account_summary", account=None, agent_id="writer") == (
        "agent_mismatch"
    )
    auth.verify(root, tool="account_summary", account=None, now=NOW, case_id="case-7")


def test_read_only_blocks_writes(auth, root):
    auth.verify(root, tool="save_draft", account=None, writes=True, now=NOW)
    ro = auth.attenuate(root, "analyst", read_only=True, now=NOW)
    assert deny_reason(auth, ro, tool="save_draft", account=None, writes=True) == "read_only"
    auth.verify(ro, tool="save_draft", account=None, writes=False, now=NOW)


# ---------------------------------------------------------------- expiry


def test_expiry(auth, root):
    auth.verify(root, tool="account_summary", account=None, now=NOW + timedelta(minutes=59))
    auth.verify(root, tool="account_summary", account=None, now=NOW + timedelta(hours=1))
    late = NOW + timedelta(hours=1, seconds=1)
    assert deny_reason(auth, root, tool="account_summary", account=None, now=late) == "expired"


def test_attenuated_expiry_is_shorter(auth, root):
    short = auth.attenuate(root, "analyst", ttl=timedelta(minutes=5), now=NOW)
    auth.verify(short, tool="account_summary", account=None, now=NOW + timedelta(minutes=5))
    later = NOW + timedelta(minutes=6)
    assert deny_reason(auth, short, tool="account_summary", account=None, now=later) == "expired"


def test_cannot_attenuate_expired_token(auth, root):
    with pytest.raises(AttenuationError):
        auth.attenuate(root, "analyst", now=NOW + timedelta(hours=2))


def test_datalog_backstop_enforces_expiry_alone(auth, root):
    """Even if the Python check were skipped, the token's own Datalog check denies late use."""
    tok = ba.Biscuit.from_base64(root, ba.PublicKey(auth.public_key))
    ab = ba.AuthorizerBuilder()
    ab.add_fact(ba.Fact("time({t})", {"t": NOW + timedelta(hours=2)}))
    ab.add_fact(ba.Fact("operation({o})", {"o": "account_summary"}))
    ab.add_fact(ba.Fact("write(false)"))
    ab.add_fact(ba.Fact("no_account(true)"))
    ab.add_policy(ba.Policy("allow if true"))
    with pytest.raises(ba.AuthorizationError):
        ab.build(tok).authorize()


# ---------------------------------------------------------------- widening attempts


@pytest.mark.parametrize(
    "kw",
    [
        {"tools": TOOLS + ["close_alert"]},
        {"tools": ["file_report"]},
        {"accounts": ACCOUNTS + ["B9:X"]},
        {"ttl": timedelta(hours=2)},
    ],
)
def test_widening_from_root_fails(auth, root, kw):
    with pytest.raises(AttenuationError):
        auth.attenuate(root, "analyst", now=NOW, **kw)


def test_read_only_cannot_be_lifted(auth, root):
    ro = auth.attenuate(root, "analyst", read_only=True, now=NOW)
    with pytest.raises(AttenuationError):
        auth.attenuate(ro, "writer", read_only=False, now=NOW)


def test_any_accounts_can_narrow_to_a_list_but_not_back(auth):
    tok = auth.mint_case_token("case-7", "lead", ["account_summary"], None, now=NOW)
    narrow = auth.attenuate(tok, "analyst", accounts=["B1:A1"], now=NOW)
    assert auth.inspect(narrow).accounts == frozenset({"B1:A1"})
    with pytest.raises(AttenuationError):
        auth.attenuate(narrow, "x", accounts=["B1:A1", "B2:A2"], now=NOW)
    # passing accounts=None inherits, it does not reset to "any"
    again = auth.attenuate(narrow, "x", accounts=None, now=NOW)
    assert auth.inspect(again).accounts == frozenset({"B1:A1"})


def test_raw_append_cannot_widen(auth, root):
    """A holder who bypasses attenuate() and appends a hand-made block that claims more tools,
    accounts, a later expiry and write access still gets nothing new."""
    narrow = auth.attenuate(
        root,
        "analyst",
        tools=["account_summary"],
        accounts=["B1:A1"],
        read_only=True,
        ttl=timedelta(minutes=5),
        now=NOW,
    )
    tok = ba.Biscuit.from_base64(narrow, ba.PublicKey(auth.public_key))
    evil = ba.BlockBuilder(
        """holder(2, "analyst");
        hop_tool("account_summary"); hop_tool("close_alert");
        tool("close_alert"); account("B9:X"); hop_account("B9:X");
        hop_expires(2030-01-01T00:00:00Z); hop_read_only(false); read_only(false);"""
    )
    forged = tok.append(evil).to_base64()
    p = auth.inspect(forged)
    assert p.tools == frozenset({"account_summary"})
    assert p.accounts == frozenset() and p.read_only  # {"B1:A1"} & {"B9:X"}: narrower still
    assert p.expires_at == NOW + timedelta(minutes=5)
    assert deny_reason(auth, forged, tool="close_alert", account=None) == "tool_not_allowed"
    assert deny_reason(auth, forged, tool="account_summary", account="B9:X") == (
        "account_not_allowed"
    )
    later = NOW + timedelta(hours=1)
    assert deny_reason(auth, forged, tool="account_summary", account=None, now=later) == "expired"


def test_raw_block_without_our_facts_is_malformed(auth, root):
    tok = ba.Biscuit.from_base64(root, ba.PublicKey(auth.public_key))
    forged = tok.append(ba.BlockBuilder('tool("close_alert");')).to_base64()
    assert deny_reason(auth, forged, tool="account_summary", account=None) == "malformed"


# ---------------------------------------------------------------- forged / edited tokens


def test_wrong_root_key_rejected(root):
    other = Authority.ephemeral()
    with pytest.raises(AuthzError) as ei:
        other.verify(root, tool="account_summary", account=None, now=NOW)
    assert ei.value.reason == "bad_signature"


def test_token_minted_by_attacker_rejected(auth):
    attacker = Authority.ephemeral()
    fake = attacker.mint_case_token("case-7", "case_lead", ["close_alert"], now=NOW)
    assert deny_reason(auth, fake, tool="close_alert", account=None) == "bad_signature"


def test_edited_bytes_rejected(auth, root):
    raw = bytearray(base64.urlsafe_b64decode(root + "=" * (-len(root) % 4)))
    for pos in (10, len(raw) // 2, len(raw) - 10):
        bad = bytearray(raw)
        bad[pos] ^= 0x01
        edited = base64.urlsafe_b64encode(bytes(bad)).decode().rstrip("=")
        assert deny_reason(auth, edited, tool="account_summary", account=None) in (
            "bad_signature",
            "bad_token",
        )


@pytest.mark.parametrize("junk", ["", "not-a-token", "AAAA"])
def test_garbage_rejected(auth, junk):
    assert deny_reason(auth, junk, tool="account_summary", account=None) in (
        "bad_signature",
        "bad_token",
    )


# ---------------------------------------------------------------- chains


def test_three_hop_chain_narrows(auth, root):
    lead = auth.agent_key("case_lead")
    analyst = auth.agent_key("transaction_analyst:case-7")
    pattern = auth.agent_key("pattern_specialist")
    t1 = auth.attenuate(
        root,
        "transaction_analyst:case-7",
        tools=["account_summary", "list_transactions", "counterparties", "get_transaction"],
        ttl=timedelta(minutes=30),
        signer=lead,
        now=NOW,
    )
    t2 = auth.attenuate(
        t1,
        "pattern_specialist",
        tools=["account_summary", "get_transaction"],
        accounts=["B1:A1", "B2:A2"],
        signer=analyst,
        now=NOW,
    )
    t3 = auth.attenuate(
        t2,
        "verifier",
        tools=["get_transaction"],
        accounts=["B1:A1"],
        read_only=True,
        ttl=timedelta(minutes=10),
        signer=pattern,
        now=NOW,
    )
    p1, p2, p3 = (auth.inspect(t) for t in (t1, t2, t3))
    assert p1.chain == ("case_lead", "transaction_analyst:case-7")
    assert p3.chain == ("case_lead", "transaction_analyst:case-7", "pattern_specialist", "verifier")
    assert p3.agent_id == "verifier" and p3.case_id == "case-7"
    assert p3.hop_signed == (True, True, True)
    assert p1.tools > p2.tools > p3.tools == frozenset({"get_transaction"})
    assert p1.accounts == frozenset(ACCOUNTS)
    assert p2.accounts == frozenset({"B1:A1", "B2:A2"}) > p3.accounts
    assert (p1.read_only, p2.read_only, p3.read_only) == (False, False, True)
    assert p1.expires_at == NOW + timedelta(minutes=30) == p2.expires_at
    assert p3.expires_at == NOW + timedelta(minutes=10)
    auth.verify(t3, tool="get_transaction", account="B1:A1", now=NOW, agent_id="verifier")
    assert deny_reason(auth, t3, tool="account_summary", account="B1:A1") == "tool_not_allowed"
    assert deny_reason(auth, t3, tool="get_transaction", account="B2:A2") == ("account_not_allowed")
    # each token's own holder still has its own rights
    auth.verify(t2, tool="account_summary", account="B2:A2", now=NOW)


def test_hop_signature_must_match_delegator(auth, root):
    auth.agent_key("case_lead")
    mallory = auth.agent_key("mallory")
    # mallory is registered, but the delegator of hop 1 is case_lead -> rejected
    with pytest.raises(AttenuationError):
        auth.attenuate(root, "analyst", signer=mallory, now=NOW)
    tok = ba.Biscuit.from_base64(root, ba.PublicKey(auth.public_key))
    block = ba.BlockBuilder(None)
    block.add_fact(ba.Fact('holder(1, "analyst")'))
    scope = identity._BlockScope("analyst", frozenset(TOOLS), None, False, NOW + timedelta(hours=1))
    identity._scope_code(block, "hop_", scope)
    third = tok.third_party_request().create_block(mallory.keypair.private_key, block)
    forged = tok.append_third_party(mallory.keypair.public_key, third).to_base64()
    assert deny_reason(auth, forged, tool="account_summary", account=None) == "bad_hop_signature"


def test_require_signed_hops(root, auth):
    strict = Authority.from_public_key(
        auth.public_key, auth.agent_public_keys, require_signed_hops=True
    )
    unsigned = auth.attenuate(root, "analyst", now=NOW)
    with pytest.raises(AuthzError) as ei:
        strict.verify(unsigned, tool="account_summary", account=None, now=NOW)
    assert ei.value.reason == "unsigned_hop"
    signed = auth.attenuate(root, "analyst", signer=auth.agent_key("case_lead"), now=NOW)
    # strict was built before case_lead had a key, so it must learn it first
    with pytest.raises(AuthzError) as ei:
        strict.verify(signed, tool="account_summary", account=None, now=NOW)
    assert ei.value.reason == "bad_hop_signature"
    strict.register_agent_public_key("case_lead", auth.agent_key("case_lead").public_key)
    assert strict.verify(signed, tool="account_summary", account=None, now=NOW).hop_signed == (
        True,
    )


def test_verify_only_authority_cannot_mint(auth, root):
    v = Authority.from_public_key(auth.public_key)
    v.verify(root, tool="account_summary", account=None, now=NOW)
    with pytest.raises(identity.IdentityError):
        v.mint_case_token("case-7", "x", ["account_summary"])


def test_max_hops(auth, root):
    tok = root
    for i in range(MAX_HOPS):
        tok = auth.attenuate(tok, f"a{i}", now=NOW)
    with pytest.raises(AttenuationError):
        auth.attenuate(tok, "one-too-many", now=NOW)


def test_bad_identifiers_rejected(auth):
    for bad in ['x"); tool("close_alert', "a\nb", "", "x" * 200]:
        with pytest.raises(ValueError):
            auth.mint_case_token("case-7", bad, ["account_summary"], now=NOW)
    with pytest.raises(TypeError):
        auth.mint_case_token("case-7", "lead", "account_summary", now=NOW)


# ---------------------------------------------------------------- keys on disk, module API


def test_keys_persist_on_disk(tmp_path):
    a1 = Authority(tmp_path / "keys")
    k1 = a1.agent_key("transaction_analyst:case-7")
    tok = a1.mint_case_token("case-7", "lead", ["account_summary"], now=NOW)
    a2 = Authority(tmp_path / "keys")
    assert a2.public_key == a1.public_key
    assert a2.agent_public_keys["transaction_analyst:case-7"] == k1.public_key
    a2.verify(tok, tool="account_summary", account=None, now=NOW)
    assert (tmp_path / "keys" / "root.key").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "keys" / "root.pub").read_text().strip() == a1.public_key


def test_module_level_functions(auth, root):
    t = identity.attenuate(root, "analyst", tools=["account_summary"], now=NOW, authority=auth)
    p = identity.verify(t, tool="account_summary", account="B1:A1", now=NOW, authority=auth)
    assert p.chain == ("case_lead", "analyst")


# ---------------------------------------------------------------- property-style


def _random_request(rng, cur):
    """A random attenuation request; about half of them try to widen something."""
    kw = {}
    if rng.random() < 0.7:
        pool = TOOLS + ["close_alert", "file_report"]
        kw["tools"] = rng.sample(pool, rng.randint(0, len(pool)))
    if rng.random() < 0.5:
        pool = ACCOUNTS + ["B9:X", "B8:Y"]
        kw["accounts"] = rng.sample(pool, rng.randint(0, len(pool)))
    if rng.random() < 0.4:
        kw["read_only"] = rng.random() < 0.5
    if rng.random() < 0.5:
        kw["ttl"] = timedelta(minutes=rng.randint(1, 120))
    return kw


def test_random_attenuation_sequences_never_widen(auth):
    rng = random.Random(20261214)
    widen_attempts = 0
    for _ in range(25):
        tok = auth.mint_case_token(
            "case-7", "lead", TOOLS, rng.choice([None, ACCOUNTS]), ttl=timedelta(hours=1), now=NOW
        )
        cur = auth.inspect(tok)
        for depth in range(6):
            kw = _random_request(rng, cur)
            try:
                nxt_tok = auth.attenuate(tok, f"agent{depth}", now=NOW, **kw)
            except AttenuationError:
                widen_attempts += 1
                continue
            nxt = auth.inspect(nxt_tok)
            assert nxt.tools <= cur.tools
            if cur.accounts is not None:
                assert nxt.accounts is not None and nxt.accounts <= cur.accounts
            assert nxt.read_only >= cur.read_only
            assert nxt.expires_at <= cur.expires_at
            assert nxt.chain[:-1] == cur.chain and nxt.case_id == cur.case_id
            # every tool the narrower token allows, the parent allowed; nothing else verifies
            for t in TOOLS + ["close_alert", "file_report"]:
                try:
                    auth.verify(nxt_tok, tool=t, account=None, now=NOW)
                    assert t in cur.tools
                except AuthzError:
                    assert t not in nxt.tools
            tok, cur = nxt_tok, nxt
    assert widen_attempts > 10  # the generator really did try to widen


# ---------------------------------------------------------------- signed roles


@pytest.fixture
def lead_root(auth):
    return auth.mint_case_token(
        "case-7", "case_lead", TOOLS, ACCOUNTS, ttl=timedelta(hours=1), role="case_lead", now=NOW
    )


def test_role_is_minted_into_the_authority_block(auth, root, lead_root):
    assert auth.inspect(lead_root).role == "case_lead"
    p = auth.verify(lead_root, tool="save_draft", account=None, now=NOW, writes=True)
    assert p.role == "case_lead"
    assert auth.inspect(root).role is None  # no role minted: the policy layer denies
    assert 'role(0, "case_lead")' in ba.Biscuit.from_base64(
        lead_root, ba.PublicKey(auth.public_key)
    ).block_source(0)
    with pytest.raises(ValueError):
        auth.mint_case_token("case-7", "case_lead", TOOLS, role='x"; tool("y")', now=NOW)


def test_attenuating_your_own_token_keeps_the_role(auth, lead_root):
    lead = auth.agent_key("case_lead")
    t = auth.attenuate(lead_root, "case_lead", tools=["save_draft"], now=NOW)
    assert auth.inspect(t).role == "case_lead"
    t = auth.attenuate(lead_root, "case_lead", tools=["save_draft"], role="case_lead", now=NOW)
    assert auth.inspect(t).role == "case_lead"
    with pytest.raises(AttenuationError, match="cannot change the role"):
        auth.attenuate(lead_root, "case_lead", role="verifier", signer=lead, now=NOW)


def test_delegator_sets_the_childs_role_and_signs_it(auth, lead_root):
    lead = auth.agent_key("case_lead")
    t1 = auth.attenuate(
        lead_root, "analyst-1", tools=TOOLS[:4], role="transaction_analyst", signer=lead, now=NOW
    )
    p1 = auth.verify(t1, tool="account_summary", account="B1:A1", now=NOW, agent_id="analyst-1")
    assert p1.role == "transaction_analyst" and p1.hop_signed == (True,)
    # the analyst narrows its own token: role carried, unchangeable
    t2 = auth.attenuate(t1, "analyst-1", tools=["get_transaction"], now=NOW)
    assert auth.inspect(t2).role == "transaction_analyst"
    # the analyst delegates on: it names (and signs) the next role
    analyst = auth.agent_key("analyst-1")
    t3 = auth.attenuate(
        t1, "verifier-1", tools=["get_transaction"], role="verifier", signer=analyst, now=NOW
    )
    assert auth.inspect(t3).role == "verifier"
    assert [auth.inspect(t).role for t in (lead_root, t1, t3)] == [
        "case_lead",
        "transaction_analyst",
        "verifier",
    ]


def test_a_role_for_another_agent_needs_the_delegators_signature(auth, lead_root):
    with pytest.raises(AttenuationError, match="signed by the delegator"):
        auth.attenuate(lead_root, "analyst-1", role="transaction_analyst", now=NOW)
    # an unsigned hop to another agent carries no role (and is rejected in strict mode)
    unsigned = auth.attenuate(lead_root, "analyst-1", now=NOW)
    assert auth.inspect(unsigned).role is None
    # a signed hop that names no role: no role either
    signed = auth.attenuate(lead_root, "analyst-1", signer=auth.agent_key("case_lead"), now=NOW)
    assert auth.inspect(signed).role is None


def _raw_hop(auth, token, holder, idx, role_facts, signer=None):
    tok = ba.Biscuit.from_base64(token, ba.PublicKey(auth.public_key))
    block = ba.BlockBuilder(None)
    block.add_fact(ba.Fact("holder({i}, {a})", {"i": idx, "a": holder}))
    for i, r in role_facts:
        block.add_fact(ba.Fact("role({i}, {r})", {"i": i, "r": r}))
    scope = identity._BlockScope(holder, frozenset(TOOLS), None, False, NOW + timedelta(hours=1))
    identity._scope_code(block, "hop_", scope)
    if signer is None:
        return tok.append(block).to_base64()
    third = tok.third_party_request().create_block(signer.keypair.private_key, block)
    return tok.append_third_party(signer.keypair.public_key, third).to_base64()


def test_hand_made_blocks_cannot_change_or_forge_a_role(auth, lead_root):
    # the holder appends a block to itself claiming another role
    evil = _raw_hop(auth, lead_root, "case_lead", 1, [(1, "verifier")])
    assert deny_reason(auth, evil, tool="save_draft", account=None) == "role_changed"
    # ... or signs it with its own key: still not allowed to change its role
    evil = _raw_hop(auth, lead_root, "case_lead", 1, [(1, "verifier")], auth.agent_key("case_lead"))
    assert deny_reason(auth, evil, tool="save_draft", account=None) == "role_changed"
    # unsigned hop to someone else claiming a role: the claim is ignored (no role)
    claim = _raw_hop(auth, lead_root, "intruder", 1, [(1, "case_lead")])
    assert auth.inspect(claim).role is None
    # a hop signed by someone other than the delegator is rejected outright
    mallory = auth.agent_key("mallory")
    forged = _raw_hop(auth, lead_root, "intruder", 1, [(1, "case_lead")], mallory)
    assert deny_reason(auth, forged, tool="save_draft", account=None) == "bad_hop_signature"
    # two roles, or a role for another block index, are malformed
    two = _raw_hop(auth, lead_root, "case_lead", 1, [(1, "case_lead"), (1, "verifier")])
    assert deny_reason(auth, two, tool="save_draft", account=None) == "malformed"
    wrong_idx = _raw_hop(auth, lead_root, "x", 1, [(0, "case_lead")])
    assert deny_reason(auth, wrong_idx, tool="save_draft", account=None) == "malformed"


def test_strict_authority_requires_signed_role_hops(auth, lead_root):
    lead = auth.agent_key("case_lead")
    strict = Authority.from_public_key(
        auth.public_key, auth.agent_public_keys, require_signed_hops=True
    )
    t = auth.attenuate(lead_root, "writer-1", role="report_writer", signer=lead, now=NOW)
    assert strict.inspect(t).role == "report_writer"
    unsigned = auth.attenuate(lead_root, "writer-1", now=NOW)
    with pytest.raises(AuthzError) as ei:
        strict.inspect(unsigned)
    assert ei.value.reason == "unsigned_hop"


def test_module_level_attenuate_passes_the_role(auth, lead_root):
    lead = auth.agent_key("case_lead")
    t = identity.attenuate(
        lead_root, "analyst-1", role="transaction_analyst", signer=lead, authority=auth, now=NOW
    )
    assert auth.inspect(t).role == "transaction_analyst"
