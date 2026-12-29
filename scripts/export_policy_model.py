"""Export the Cedar policies as a finite decision table for the Lean proofs (docs/lean-proofs.md).

    uv run python scripts/export_policy_model.py          # rewrite lean/AmlPolicy/Generated.lean
    uv run python scripts/export_policy_model.py --check  # exit 1 if the checked-in file differs

The real policies (``policies/*.cedar``) are evaluated with the real engine
(``aml_triage.core.policy.PolicyEngine``, i.e. cedarpy) over a finite space:

- every role in ``policy.ROLE_TOOLS``, the empty role ``""`` (a token with no trusted role) and
  one role string that no policy names;
- every tool the gateway can classify: ``TOOL_CATALOG``, ``GUARDED_TOOLS``, the three memory
  tools resolved once per memory layer (``core.memory.memory_tool_spec``), the memory v2 tools
  (``core.memory.memory_v2_tool_spec``, one fixed group each), and one tool that is in no list
  (``UNKNOWN_TOOL``);
- every context: ``args_contain_pii`` true/false, the accounts the call names in/out of the
  case's account set, and a read-only token true/false.

The accounts a call names come from the tool's ``account_args``, as in the gateway: a tool with
no account arguments always sends ``accounts = []``, so the in/out-of-case flag cannot affect it.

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
CTX_FIELDS = ("argsContainPii", "accountsInCase", "readOnlyToken")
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
    out.append((UNKNOWN, UNKNOWN, policy.UNKNOWN_TOOL))
    return out


def contexts() -> list[tuple[bool, bool, bool]]:
    """(argsContainPii, accountsInCase, readOnlyToken), all 8, false before true."""
    return list(itertools.product((False, True), repeat=3))


def decide(engine: policy.PolicyEngine, role: str, mcp_name: str, spec: policy.ToolSpec,
           ctx: tuple[bool, bool, bool]) -> bool:  # fmt: skip
    pii, in_case, read_only = ctx
    # the fields policy.py reads from identity.Principal
    principal = SimpleNamespace(
        agent_id="agent",
        case_id="case-1",
        accounts=None,
        read_only=read_only,
        chain=("orchestrator", "agent"),
        role=role,
    )
    named = [CASE_ACCOUNT if in_case else OTHER_ACCOUNT for _ in spec.account_args]
    context = {"case_accounts": [CASE_ACCOUNT], "accounts": named, "args_contain_pii": pii}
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


def _lit(i: int, value: bool) -> str:
    return f"c.{CTX_FIELDS[i]}" if value else f"!c.{CTX_FIELDS[i]}"


def formula(row: list[bool]) -> str:
    """A Bool expression in ``c`` equal to the row (indexed like contexts()).

    Tries ``true`` / one conjunction of literals (a cube) first, then falls back to the explicit
    disjunction of the true contexts. Exactness is checked here, not assumed."""
    ctxs = contexts()
    trues = [c for c, v in zip(ctxs, row, strict=True) if v]
    if len(trues) == len(ctxs):
        return "true"
    # smallest cube: the literals shared by every true context
    fixed = [(i, trues[0][i]) for i in range(3) if all(c[i] == trues[0][i] for c in trues)]
    cube = [c for c in ctxs if all(c[i] == v for i, v in fixed)]
    if cube == trues:
        return " && ".join(_lit(i, v) for i, v in fixed)
    terms = ["(" + " && ".join(_lit(i, v) for i, v in enumerate(c)) + ")" for c in trues]
    return " || ".join(terms)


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
    w("  evaluated; a pair of (role, tool) not listed in `permitted` is denied in all 8 contexts.")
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
    w("/-- The context facts the policies read. -/")
    w("structure Ctx where")
    w("  /-- the gateway's PII detector fired on the call's arguments -/")
    w("  argsContainPii : Bool")
    w("  /-- every account the call names (its `account_args`) is in the case's account set -/")
    w("  accountsInCase : Bool")
    w("  /-- the agent's capability token is read-only -/")
    w("  readOnlyToken : Bool")
    w("  deriving DecidableEq, Repr")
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
    w("instance : Enum Ctx where")
    w("  all := [")
    ctxs = contexts()
    for i, c in enumerate(ctxs):
        w("    ⟨" + ", ".join(_bool(v) for v in c) + "⟩" + ("," if i < len(ctxs) - 1 else "]"))
    w("  complete := by")
    w("    intro ⟨a, b, c⟩")
    w("    cases a <;> cases b <;> cases c <;> decide")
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
    w("/-- Cedar's decision for every role, tool and context. -/")
    w("def permitted (r : Role) (t : Tool) (c : Ctx) : Bool :=")
    w("  match r, t with")
    n_allowed = 0
    for lrole, _ in role_list:
        for lname, _, _ in tool_list:
            row = table[(lrole, lname)]
            if any(row):
                n_allowed += sum(row)
                w(f"  | .{lrole}, .{lname} => {formula(row)}")
    w("  | _, _ => false")
    w("")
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
