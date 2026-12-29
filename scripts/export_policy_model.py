"""Export the Cedar policies as a finite decision table for the Lean proofs (docs/lean-proofs.md).

    uv run python scripts/export_policy_model.py          # rewrite lean/AmlPolicy/Generated.lean
    uv run python scripts/export_policy_model.py --check  # exit 1 if the checked-in file differs

The real policies (``policies/*.cedar``) are evaluated with the real engine
(``aml_triage.core.policy.PolicyEngine``, i.e. cedarpy) over a finite space:

- every role in ``policy.ROLE_TOOLS``, the empty role ``""`` (a token with no trusted role) and
  one role string that no policy names;
- every tool the gateway can classify: ``TOOL_CATALOG`` (with the workspace tools ``ws_read``
  / ``ws_write``), ``ORCHESTRATOR_TOOLS`` (``recommend_low_priority``, ``vendor_screen``),
  ``GUARDED_TOOLS``, the three memory tools resolved once per memory layer
  (``core.memory.memory_tool_spec``), the memory v2 tools (``core.memory.memory_v2_tool_spec``,
  one fixed group each), the skill tools resolved once per skills group
  (``agent.skills_server.skills_tool_spec``: ``skill_list``, ``skill_get`` per owning role and
  for playbooks), and one tool that is in no list (``UNKNOWN_TOOL``);
- every context: ``args_contain_pii`` true/false, the accounts the call names in/out of the
  case's account set, a read-only token true/false, the session tainted or not
  (``context.session.tainted``), and the four case facts on ``context.case``: duties checked
  true/false, ``open_duties`` 0 or 1, ``needs_human`` 0 or 1, ``triage_percentile`` 89 or 90
  (the values each side of the policies' thresholds ``> 0`` and ``>= 90``). 2^8 = 256 contexts.

The accounts a call names come from the tool's ``account_args``, as in the gateway: a tool with
no account arguments always sends ``accounts = []``, so the in/out-of-case flag cannot affect it.

Only Tool requests are exported. The File half of a workspace call (``PolicyEngine.evaluate_file``,
policies/workspace.cedar) is not in the table; SymCC covers it (``Agent x read/write_draft x
File``, scripts/cedar_analysis.py) and tests/test_workspace_cedar.py has its decision matrix.

The output is deterministic (no timestamps, fixed orders), so tests/test_policy_model_export.py
can regenerate it and fail if the checked-in file drifts from the policies.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from aml_triage.agent import skills_server as skills_mod  # noqa: E402
from aml_triage.core import memory as memory_mod  # noqa: E402
from aml_triage.core import policy  # noqa: E402

OUT = ROOT / "lean" / "AmlPolicy" / "Generated.lean"
NO_ROLE = "no_role"  # Lean name for the empty role ""
# A role string no policy names (e.g. a typo or a role a delegator made up). Policies compare
# principal.role with string literals, so every such string behaves like this one.
OTHER_ROLE = ("other_role", "unlisted_role")
UNKNOWN = "unknown_tool"
MEMORY_TOOLS = ("memory_search", "memory_get", "memory_write")
CASE_ACCOUNT = "bank:in_case"
OTHER_ACCOUNT = "bank:out_of_case"
CTX_FIELDS = (
    "argsContainPii",
    "accountsInCase",
    "readOnlyToken",
    "sessionTainted",
    "dutiesChecked",
    "hasOpenDuties",
    "hasNeedsHuman",
    "triageTop",
)
CTX_DOCS = (
    "the gateway's PII detector fired on the call's arguments",
    "every account the call names (its `account_args`) is in the case's account set",
    "the agent's capability token is read-only",
    "the gateway session has received untrusted text (context.session.tainted)",
    "the reporting-obligations check ran (context.case.duties_checked)",
    "the check found an open reporting duty (context.case.open_duties > 0; exported as 1 vs 0)",
    "the check found an item that needs a person (context.case.needs_human > 0; 1 vs 0)",
    "the triage percentile is in the top decile (context.case.triage_percentile >= 90; 90 vs 89)",
)
# The table is exported factorised: the three call fields and the five session/case fields
# enter Cedar's decision through separate conjuncts, permitted = base(call) && gate(env). The
# exporter checks this on every row (``factor``) and refuses to write a table that does not
# factor, so the Lean `permitted` is still exactly Cedar's decision on all 256 contexts.
N_CALL = 3
CALL_FIELDS = CTX_FIELDS[:N_CALL]
ENV_FIELDS = CTX_FIELDS[N_CALL:]
# Representative Cedar values for the four case facts (false, true). The policies compare only
# against these thresholds (checked by reading policies/low-priority.cedar; SymCC covers every
# Long value).
OPEN_DUTIES = (0, 1)
NEEDS_HUMAN = (0, 1)
TRIAGE_PERCENTILE = (89, 90)
ACTION_NAMES = {a: a for a in policy.ACTIONS}
LEAN_KEYWORDS = {
    "def", "theorem", "fun", "match", "with", "end", "if", "then", "else", "do", "let", "in",
    "have", "show", "from", "at", "by", "open", "namespace", "section", "structure", "class",
    "instance", "where", "deriving", "inductive", "import", "true", "false", "none", "some",
}  # fmt: skip
_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")


def roles() -> list[tuple[str, str]]:
    """(Lean name, Cedar role string): policy.ROLE_TOOLS order, then the empty role, then a role
    string no policy names."""
    out = [(r, r) for r in policy.ROLE_TOOLS]
    out.append((NO_ROLE, ""))
    out.append(OTHER_ROLE)
    return out


def tools() -> list[tuple[str, str, policy.ToolSpec]]:
    """(Lean name, MCP tool name, spec) for every tool the gateway can classify, fixed order."""
    out = [(n, n, s) for n, s in policy.TOOL_CATALOG.items()]
    out += [(n, n, s) for n, s in policy.ORCHESTRATOR_TOOLS.items()]
    out += [(n, n, s) for n, s in policy.GUARDED_TOOLS.items()]
    for tool in MEMORY_TOOLS:
        for layer in memory_mod.LAYERS:
            args = (
                {"item_id": f"m-{layer}-{'0' * 16}"} if tool == "memory_get" else {"layer": layer}
            )
            out.append((f"{tool}_{layer}", tool, memory_mod.memory_tool_spec(tool, args)))
    # memory v2: one fixed ToolGroup per tool, as the gateway routes them
    for tool in memory_mod.MEMORY_V2_TOOLS:
        out.append((tool, tool, memory_mod.memory_v2_tool_spec(tool)))
    # skills: skill_list reads the index; skill_get resolves to the owning role's group (or the
    # playbooks group), as the gateway routes it (agent.skills_server.skills_tool_spec)
    out.append(("skill_list", "skill_list", policy.ToolSpec("read", (skills_mod.INDEX_GROUP,))))
    for role in skills_mod.SKILL_ROLES:
        spec = policy.ToolSpec("read", (skills_mod.skill_group(role),))
        out.append((f"skill_get_{role}", "skill_get", spec))
    spec = policy.ToolSpec("read", (skills_mod.PLAYBOOK_GROUP,))
    out.append(("skill_get_playbooks", "skill_get", spec))
    out.append((UNKNOWN, UNKNOWN, policy.UNKNOWN_TOOL))
    return out


def contexts() -> list[tuple[bool, ...]]:
    """One tuple per CTX_FIELDS combination, all 256, false before true (lexicographic)."""
    return list(itertools.product((False, True), repeat=len(CTX_FIELDS)))


def analysis_contexts() -> list[tuple[bool, ...]]:
    """The cedarpy fallback's space (scripts/cedar_analysis.py): the 8 call contexts crossed
    with 6 session/case contexts (clear and untainted, tainted, duties unchecked, an open duty,
    an item that needs a person, top-decile triage). Smaller than contexts(), so the mutation
    check stays fast; a test, not a proof (SymCC is the proof)."""
    clear = (False, True, False, False, False)
    envs = [
        clear,
        (True, True, False, False, False),
        (False, False, False, False, False),
        (False, True, True, False, False),
        (False, True, False, True, False),
        (False, True, False, False, True),
    ]
    calls = list(itertools.product((False, True), repeat=N_CALL))
    return [c + e for c in calls for e in envs]


def cedar_context(ctx: tuple[bool, ...], spec: policy.ToolSpec) -> dict:
    """The gateway context (core.policy.PolicyEngine.evaluate) for one exported context."""
    pii, in_case, _ro, tainted, checked, open_d, needs, top = ctx
    named = [CASE_ACCOUNT if in_case else OTHER_ACCOUNT for _ in spec.account_args]
    return {
        "case_accounts": [CASE_ACCOUNT],
        "accounts": named,
        "args_contain_pii": pii,
        "session": policy.Session(tainted, ("export",) if tainted else ()),
        "case_facts": policy.CaseFacts(
            duties_checked=checked,
            open_duties=OPEN_DUTIES[open_d],
            needs_human=NEEDS_HUMAN[needs],
            triage_percentile=TRIAGE_PERCENTILE[top],
        ),
    }


def decide(engine: policy.PolicyEngine, role: str, mcp_name: str, spec: policy.ToolSpec,
           ctx: tuple[bool, ...]) -> bool:  # fmt: skip
    read_only = ctx[2]
    # the fields policy.py reads from identity.Principal
    principal = SimpleNamespace(
        agent_id="agent",
        case_id="case-1",
        accounts=None,
        read_only=read_only,
        chain=("orchestrator", "agent"),
        role=role,
    )
    context = cedar_context(ctx, spec)
    d = engine.evaluate(principal, spec.action, spec.resource(mcp_name), context)
    if d.errors:
        raise RuntimeError(f"Cedar error for {role!r} {mcp_name} {ctx}: {d.errors}")
    return d.allow


def build_table(engine: policy.PolicyEngine | None = None):
    engine = engine or policy.PolicyEngine()
    table: dict[tuple[str, str], list[bool]] = {}
    for (lrole, crole), (lname, mcp, spec) in itertools.product(roles(), tools()):
        table[(lrole, lname)] = [decide(engine, crole, mcp, spec, c) for c in contexts()]
    return engine, table


def _lit(name: str, value: bool) -> str:
    return f"c.{name}" if value else f"!c.{name}"


def _eval(expr_terms: list[list[tuple[int, bool]]], ctx: tuple[bool, ...]) -> bool:
    return any(all(ctx[i] == v for i, v in term) for term in expr_terms)


def formula(row: list[bool], fields: tuple[str, ...] = CTX_FIELDS) -> str:
    """A Bool expression in ``c`` (fields ``fields``) equal to ``row``, which is indexed like
    ``itertools.product((False, True), repeat=len(fields))``.

    Tries ``true`` / one conjunction of literals (a cube) first. Otherwise it keeps only the
    fields the row depends on (flipping one changes the value somewhere) and writes the
    disjunction of the true assignments of those fields. Exactness is checked here, not assumed.
    """
    n = len(fields)
    ctxs = list(itertools.product((False, True), repeat=n))
    trues = [c for c, v in zip(ctxs, row, strict=True) if v]
    if not trues:
        return "false"
    if len(trues) == len(ctxs):
        return "true"
    # smallest cube: the literals shared by every true context
    fixed = [(i, trues[0][i]) for i in range(n) if all(c[i] == trues[0][i] for c in trues)]
    cube = [c for c in ctxs if all(c[i] == v for i, v in fixed)]
    if cube == trues:
        out = " && ".join(_lit(fields[i], v) for i, v in fixed)
        terms = [fixed]
    else:
        value = dict(zip(ctxs, row, strict=True))
        relevant = [
            i
            for i in range(n)
            if any(value[c] != value[c[:i] + (not c[i],) + c[i + 1 :]] for c in ctxs)
        ]
        seen: list[tuple[bool, ...]] = []
        for c in trues:
            key = tuple(c[i] for i in relevant)
            if key not in seen:
                seen.append(key)
        terms = [list(zip(relevant, key, strict=True)) for key in seen]
        out = " || ".join(
            "(" + " && ".join(_lit(fields[i], v) for i, v in term) + ")" for term in terms
        )
    if [_eval(terms, c) for c in ctxs] != row:
        raise AssertionError("formula does not reproduce the row")
    return out


def factor(row: list[bool]) -> tuple[list[bool], list[bool]]:
    """(base over the 8 call contexts, gate over the 32 env contexts) with
    row[call, env] == base[call] and gate[env] for every context. A row that is false
    everywhere gives two all-false rows. Raises if the row does not factor."""
    calls = list(itertools.product((False, True), repeat=N_CALL))
    envs = list(itertools.product((False, True), repeat=len(ENV_FIELDS)))
    value = dict(zip(contexts(), row, strict=True))
    base = [any(value[c + e] for e in envs) for c in calls]
    gate = [any(value[c + e] for c in calls) for e in envs]
    for c, b in zip(calls, base, strict=True):
        for e, g in zip(envs, gate, strict=True):
            if value[c + e] != (b and g):
                raise ValueError(
                    "the Cedar table no longer factors into call x session/case conjuncts "
                    f"(context {c + e}); scripts/export_policy_model.py needs the unfactored form"
                )
    return base, gate


def _check_ident(name: str) -> str:
    if not _IDENT.match(name) or name in LEAN_KEYWORDS:
        raise ValueError(f"{name!r} is not a safe Lean identifier")
    return name


def _bool(b: bool) -> str:
    return "true" if b else "false"


def render(engine: policy.PolicyEngine | None = None) -> str:
    engine, table = build_table(engine)
    role_list = roles()
    tool_list = tools()
    L: list[str] = []
    w = L.append
    w("/-")
    w("  GENERATED by scripts/export_policy_model.py from policies/*.cedar. Do not edit by hand.")
    w("  Regenerate:  uv run python scripts/export_policy_model.py")
    w("  tests/test_policy_model_export.py fails if this file differs from a fresh export.")
    w("")
    w("  `permitted r t c` is what Cedar (cedarpy, via aml_triage.core.policy.PolicyEngine)")
    w("  decides for role r calling tool t in context c. Every (role, tool, context) triple was")
    w("  evaluated (256 contexts each). It is written as base r t c.call && gate r t c.env, and")
    w("  the exporter checks that product against every evaluated triple. A (role, tool) pair")
    w("  not listed in `base` is denied in every context.")
    w("")
    w("  Policies evaluated (@id, effect):")
    for pid in sorted(engine.policies):
        w(f"    {pid} ({engine.policies[pid].effect})")
    w("-/")
    w("import AmlPolicy.Basic")
    w("")
    w("namespace AmlPolicy")
    w("")
    w('/-- Roles signed into capability tokens. `no_role` is the empty role ""; `other_role` is')
    w("    a role string no policy names. -/")
    w("inductive Role where")
    for lrole, crole in role_list:
        w(f"  | {_check_ident(lrole)}  -- Cedar principal.role = {json.dumps(crole)}")
    w("  deriving DecidableEq, Repr")
    w("")
    w("/-- Cedar actions (policies/schema.cedarschema). -/")
    w("inductive Action where")
    for a in policy.ACTIONS:
        w(f"  | {_check_ident(a)}")
    w("  deriving DecidableEq, Repr")
    w("")
    w("/-- Every tool the gateway can classify. Memory tools are split per layer, as the gateway")
    w("    resolves them per call (core.memory.memory_tool_spec); memory v2 tools have one fixed")
    w("    group each (core.memory.memory_v2_tool_spec). `unknown_tool` is in no list. -/")
    w("inductive Tool where")
    for lname, _, spec in tool_list:
        groups = ",".join(spec.groups) or "-"
        tags = ",".join(spec.tags) or "-"
        w(f"  | {_check_ident(lname)}  -- action {spec.action}; groups {groups}; tags {tags}")
    w("  deriving DecidableEq, Repr")
    w("")
    w("/-- The facts the gateway computes from the call and the token. -/")
    w("structure CallCtx where")
    for name, doc in zip(CALL_FIELDS, CTX_DOCS[:N_CALL], strict=True):
        w(f"  /-- {doc} -/")
        w(f"  {name} : Bool")
    w("  deriving DecidableEq, Repr")
    w("")
    w("/-- The facts the gateway computes from its session and the signed case facts. -/")
    w("structure EnvCtx where")
    for name, doc in zip(ENV_FIELDS, CTX_DOCS[N_CALL:], strict=True):
        w(f"  /-- {doc} -/")
        w(f"  {name} : Bool")
    w("  deriving DecidableEq, Repr")
    w("")
    w("/-- The whole context the policies read (the gateway computes all of it). -/")
    w("structure Ctx where")
    w("  call : CallCtx")
    w("  env : EnvCtx")
    w("  deriving DecidableEq, Repr")
    w("")
    for name in CALL_FIELDS:
        w(f"@[reducible] def Ctx.{name} (c : Ctx) : Bool := c.call.{name}")
    for name in ENV_FIELDS:
        w(f"@[reducible] def Ctx.{name} (c : Ctx) : Bool := c.env.{name}")
    w("")
    w("instance : Enum Role where")
    w("  all := [" + ", ".join(f".{r}" for r, _ in role_list) + "]")
    w("  complete := by intro r; cases r <;> decide")
    w("")
    w("instance : Enum Action where")
    w("  all := [" + ", ".join(f".{a}" for a in policy.ACTIONS) + "]")
    w("  complete := by intro a; cases a <;> decide")
    w("")
    w("instance : Enum Tool where")
    w("  all := [")
    names = [n for n, _, _ in tool_list]
    for i, n in enumerate(names):
        w(f"    .{n}" + ("," if i < len(names) - 1 else "]"))
    w("  complete := by intro t; cases t <;> decide")
    w("")
    ctxs = contexts()
    for struct, fields in (("CallCtx", CALL_FIELDS), ("EnvCtx", ENV_FIELDS)):
        vars_ = [f"x{i}" for i in range(len(fields))]
        w(f"instance : Enum {struct} where")
        w("  all := " + " ".join(f"[false, true].flatMap fun {v} =>" for v in vars_))
        w("    [⟨" + ", ".join(vars_) + "⟩]")
        w("  complete := by")
        w("    intro ⟨" + ", ".join(vars_) + "⟩")
        w("    " + " <;> ".join(f"cases {v}" for v in vars_) + " <;> decide")
        w("")
    w("instance : Enum Ctx where")
    w("  all := (Enum.all : List CallCtx).flatMap fun a =>")
    w("    (Enum.all : List EnvCtx).map fun b => ⟨a, b⟩")
    w("  complete := by")
    w("    intro ⟨a, b⟩")
    w("    exact List.mem_flatMap.mpr")
    w("      ⟨a, Enum.complete a, List.mem_map.mpr ⟨b, Enum.complete b, rfl⟩⟩")
    w("")
    w("/-- The Cedar action of each tool (policy.ToolSpec.action). -/")
    w("def Tool.action : Tool → Action")
    for lname, _, spec in tool_list:
        w(f"  | .{lname} => .{spec.action}")
    w("")
    for attr, doc, pred in (
        (
            "isExternal",
            'tagged "external": the call leaves the bank',
            lambda s: "external" in s.tags,
        ),
        (
            "isCommunication",
            'tagged "communication": it sends a message',
            lambda s: "communication" in s.tags,
        ),
        (
            "isVendor",
            'tagged "vendor": the outside screening vendor over A2A (pseudonymised aliases)',
            lambda s: "vendor" in s.tags,
        ),
        (
            "touchesAccount",
            "has account arguments (ToolSpec.account_args is non-empty)",
            lambda s: bool(s.account_args),
        ),
    ):
        trues = [n for n, _, s in tool_list if pred(s)]
        w(f"/-- {doc} -/")
        w(f"def Tool.{attr} : Tool → Bool")
        for n in trues:
            w(f"  | .{n} => true")
        w("  | _ => false")
        w("")
    rows = {}
    for lrole, _ in role_list:
        for lname, _, _ in tool_list:
            rows[(lrole, lname)] = factor(table[(lrole, lname)])
    w("/-- Cedar's decision, the part that depends on the call (PII, case scope, read-only). -/")
    w("def base (r : Role) (t : Tool) (c : CallCtx) : Bool :=")
    w("  match r, t with")
    for (lrole, lname), (b, _) in rows.items():
        if any(b):
            w(f"  | .{lrole}, .{lname} => {formula(b, CALL_FIELDS)}")
    w("  | _, _ => false")
    w("")
    w("/-- Cedar's decision, the part that depends on the session's taint and the case facts. -/")
    w("def gate (r : Role) (t : Tool) (c : EnvCtx) : Bool :=")
    w("  match r, t with")
    for (lrole, lname), (_, g) in rows.items():
        if any(g):
            w(f"  | .{lrole}, .{lname} => {formula(g, ENV_FIELDS)}")
    w("  | _, _ => false")
    w("")
    w("/-- Cedar's decision for every role, tool and context. The exporter checked, on all")
    w(f"    {len(ctxs)} contexts of every (role, tool), that Cedar's answer equals this. -/")
    w("def permitted (r : Role) (t : Tool) (c : Ctx) : Bool :=")
    w("  base r t c.call && gate r t c.env")
    w("")
    n_allowed = sum(sum(row) for row in table.values())
    w(f"/-- Number of (role, tool, context) triples Cedar permits, out of "
      f"{len(role_list) * len(tool_list) * len(ctxs)}. -/")  # fmt: skip
    w(f"def permittedCount : Nat := {n_allowed}")
    w("")
    w("end AmlPolicy")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument(
        "--check", action="store_true", help="exit 1 if --out differs from a fresh export"
    )
    ns = p.parse_args(argv)
    text = render()
    if ns.check:
        current = ns.out.read_text(encoding="utf-8") if ns.out.exists() else ""
        if current != text:
            print(f"{ns.out} is stale: run scripts/export_policy_model.py", file=sys.stderr)
            return 1
        print(f"{ns.out} matches the policies")
        return 0
    ns.out.parent.mkdir(parents=True, exist_ok=True)
    ns.out.write_text(text, encoding="utf-8")
    print(f"wrote {ns.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
