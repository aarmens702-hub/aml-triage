"""Static analysis of the Cedar policies (docs/cedar-analysis.md).

    uv run python scripts/cedar_analysis.py                    # every check, best backend found
    uv run python scripts/cedar_analysis.py --backend symcc    # require the real SymCC (CI)
    uv run python scripts/cedar_analysis.py --update-baseline  # re-pin policy_baselines/

Checks, each over every (principal type, action, resource type) the schema declares:

- ``never-errors``: no policy can raise a runtime error. Cedar skips a policy that errors, so an
  erroring ``forbid`` would fail open (the gateway also denies on any error, see core/policy.py).
- ``guarded``: every tool in ``policy.GUARDED_TOOLS`` (close_alert, file_report, send_email,
  notify_customer) is denied to every principal. The check runs on the tool's action over every
  resource, and for tools tagged external + communication, on every action over every resource
  carrying those tags (so a send tool mislabelled as ``read`` is still denied).
- ``change-impact``: the current policies permit nothing that the pinned baseline
  (``policy_baselines/``) did not. Widening fails with a counterexample; narrowing passes.
- ``mutation``: widened copies of the current policies, written to a temp dir, must be caught.
  Each permit with conditions loses them (change-impact must fail), a permit for close_alert
  replaces draft-only (guarded must fail), and an overflowing forbid is added (never-errors must
  fail). Deleting each forbid is reported too: one whose deletion changes nothing is redundant
  today (default deny already covers it) but stays as defence in depth.
- ``domain`` (advisory, never fails the run): any tool in the ``case_actions`` or
  ``communication`` group is denied whatever its action and other groups.

Backends:

- ``symcc``: the Cedar CLI's ``cedar symcc`` (experimental build, ``analyze`` feature) with the
  cvc5 solver. Proves each check over unbounded principals, role strings, tools, groups, tags and
  account sets.
- ``cedarpy``: the fallback when SymCC is not installed. Exhaustive evaluation with the gateway's
  own engine (``core.policy.PolicyEngine``) over the finite space of
  scripts/export_policy_model.py (9 roles, 27 tools, 8 contexts), with every tool tried under
  every action. It is a test over that space, not a proof.

Exit status 0 when every check passes, 1 when a check fails, 2 on a usage or tool error.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import cedarpy  # noqa: E402

from aml_triage.core import policy  # noqa: E402

POLICY_DIR = ROOT / "policies"
BASELINE_DIR = ROOT / "policy_baselines"
SCHEMA_FILE = policy.SCHEMA_FILE
CHECKS = ("never-errors", "guarded", "change-impact", "mutation", "domain")
DECISION_ACTIONS = ("close_alert", "file_report", "send_external")
ADVISORY_GROUPS = ("case_actions", "communication")
INT_MAX = 9223372036854775807


class AnalysisError(RuntimeError):
    """A tool or input problem (not a failed check)."""


# ---- policies and schema -------------------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    id: str
    effect: str  # "permit" | "forbid"
    text: str  # Cedar text of this one policy
    ast: dict = field(repr=False, compare=False, hash=False)


@dataclass(frozen=True)
class Signature:
    principal_type: str
    action: str
    resource_type: str

    @property
    def action_uid(self) -> str:
        return f'Action::"{self.action}"'

    def __str__(self) -> str:
        return f"{self.principal_type} {self.action} {self.resource_type}"


def _one_policy_text(pid: str, ast: dict) -> str:
    one = {"staticPolicies": {pid: ast}, "templates": {}, "templateLinks": []}
    return cedarpy.policies_from_json_str(json.dumps(one)).strip()


def parse_policies(text: str) -> list[Policy]:
    """Split a policy text into single policies. Every policy needs a unique @id; templates are
    refused (SymCC ignores them and the gateway rejects them)."""
    parsed = json.loads(cedarpy.policies_to_json_str(text))
    if parsed.get("templates"):
        raise AnalysisError("Cedar templates are not allowed: SymCC skips them")
    out: list[Policy] = []
    seen: set[str] = set()
    for pid, ast in parsed["staticPolicies"].items():
        pol_id = (ast.get("annotations") or {}).get("id")
        if not pol_id:
            raise AnalysisError(f"Cedar policy {pid} has no @id annotation")
        if pol_id in seen:
            raise AnalysisError(f"duplicate Cedar policy @id {pol_id!r}")
        seen.add(pol_id)
        out.append(Policy(pol_id, ast["effect"], _one_policy_text(pid, ast), ast))
    return sorted(out, key=lambda p: p.id)


def join(policies: Iterable[Policy]) -> str:
    return "\n\n".join(p.text for p in policies) + "\n"


def _strip_comments(text: str) -> str:
    return re.sub(r"//[^\n]*", "", text)


def _names(block: str) -> list[str]:
    return [n.strip().strip('"') for n in block.split(",") if n.strip()]


def schema_signatures(schema_text: str) -> list[Signature]:
    """Every (principal type, action, resource type) the schema's actions apply to."""
    text = _strip_comments(schema_text)
    sigs: list[Signature] = []
    for m in re.finditer(r"\baction\s+(.+?)\s+appliesTo\s*\{(.*?)\}", text, re.S):
        principals = re.search(r"principal\s*:\s*\[([^\]]*)\]", m.group(2))
        resources = re.search(r"resource\s*:\s*\[([^\]]*)\]", m.group(2))
        if not principals or not resources:
            raise AnalysisError(f"cannot read principal/resource types for action {m.group(1)!r}")
        for a, p, r in itertools.product(
            _names(m.group(1)), _names(principals.group(1)), _names(resources.group(1))
        ):
            sigs.append(Signature(p, a, r))
    if not sigs:
        raise AnalysisError("no actions found in the schema")
    return sigs


@dataclass
class PolicyDir:
    path: Path
    schema_path: Path
    policies: list[Policy]

    @property
    def text(self) -> str:
        return join(self.policies)

    @property
    def schema_text(self) -> str:
        return self.schema_path.read_text(encoding="utf-8")


def load_dir(path: Path, schema_path: Path | None = None) -> PolicyDir:
    """Read ``path/*.cedar`` and validate it (strict) against ``schema_path`` (default: the
    folder's own schema)."""
    path = Path(path)
    schema_path = Path(schema_path) if schema_path else path / SCHEMA_FILE
    files = sorted(path.glob("*.cedar"))
    if not files:
        raise AnalysisError(f"no .cedar files in {path}")
    if not schema_path.exists():
        raise AnalysisError(f"no schema at {schema_path}")
    text = "\n".join(f.read_text(encoding="utf-8") for f in files)
    schema = cedarpy.Schema.from_str(schema_path.read_text(encoding="utf-8"))
    result = cedarpy.validate_policies(text, schema)
    if not result.validation_passed:
        errs = "; ".join(str(e) for e in result.errors)
        raise AnalysisError(f"{path} fails validation against {schema_path}: {errs}")
    return PolicyDir(path, schema_path, parse_policies(text))


def write_dir(dest: Path, policies: Iterable[Policy], schema_text: str) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "policies.cedar").write_text(join(policies), encoding="utf-8")
    (dest / SCHEMA_FILE).write_text(schema_text, encoding="utf-8")
    return dest


# ---- backends ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    holds: bool
    counterexample: str = ""


class SymccBackend:
    """``cedar symcc`` (Cedar CLI built with the ``analyze`` feature) + cvc5."""

    name = "symcc"
    proves = True

    def __init__(self, cedar: str, cvc5: str, schema_text: str, workdir: Path):
        self.cedar, self.cvc5 = cedar, cvc5
        self.workdir = Path(workdir)
        self.schema = self._file(schema_text, ".cedarschema")

    def _file(self, text: str, suffix: str = ".cedar") -> Path:
        h = hashlib.sha256(text.encode()).hexdigest()[:20]
        p = self.workdir / f"{h}{suffix}"
        if not p.exists():
            p.write_text(text, encoding="utf-8")
        return p

    def _run(self, sig: Signature, args: list[str]) -> Verdict:
        cmd = [
            self.cedar, "symcc", "--cvc5-path", self.cvc5,
            "--principal-type", sig.principal_type, "--action", sig.action_uid,
            "--resource-type", sig.resource_type, "--schema", str(self.schema),
            "--error-format", "plain", "--counterexample", *args,
        ]  # fmt: skip
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        out = (proc.stdout + proc.stderr).strip()
        # `cedar symcc` exits 0 whether the property holds or not, so read the verdict line.
        if proc.returncode == 0 and "DOES NOT HOLD" in out:
            cex = out.split("Counterexample found:", 1)[-1].strip()
            return Verdict(False, cex)
        if proc.returncode == 0 and re.search(r"^\s*✓ .*: VERIFIED\s*$", out, re.M):
            return Verdict(True)
        raise AnalysisError(f"cedar symcc failed ({' '.join(args[:1])} {sig}): {out}")

    def never_errors(self, policies: list[Policy], sig: Signature) -> dict[str, Verdict]:
        """``cedar symcc never-errors`` takes exactly one policy, so run it per policy."""
        return {
            p.id: self._run(sig, ["never-errors", "--policies", str(self._file(p.text))])
            for p in policies
        }

    def always_denies(self, text: str, sig: Signature) -> Verdict:
        return self._run(sig, ["always-denies", "--policies", str(self._file(text))])

    def implies(self, text1: str, text2: str, sig: Signature) -> Verdict:
        """Every request ``text1`` allows, ``text2`` allows too."""
        f1, f2 = self._file(text1), self._file(text2)
        return self._run(sig, ["implies", "--policies1", str(f1), "--policies2", str(f2)])


def _load_exporter():
    spec = importlib.util.spec_from_file_location(
        "export_policy_model", ROOT / "scripts" / "export_policy_model.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CedarpyBackend:
    """Exhaustive evaluation over the exporter's finite space, every tool under every action."""

    name = "cedarpy"
    proves = False

    def __init__(self, schema_text: str, workdir: Path):
        exp = _load_exporter()
        self.schema_text = schema_text
        self.workdir = Path(workdir)
        self.roles = [c for _, c in exp.roles()]
        self.tools = [(mcp, spec) for _, mcp, spec in exp.tools()]
        self.contexts = exp.contexts()
        self.case_account, self.other_account = exp.CASE_ACCOUNT, exp.OTHER_ACCOUNT
        self._engines: dict[str, policy.PolicyEngine] = {}
        self._tables: dict[tuple[str, str], list[tuple[str, policy.Decision]]] = {}

    def _engine(self, text: str) -> policy.PolicyEngine:
        h = hashlib.sha256(text.encode()).hexdigest()[:20]
        if h not in self._engines:
            d = self.workdir / f"set-{h}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "policies.cedar").write_text(text, encoding="utf-8")
            (d / SCHEMA_FILE).write_text(self.schema_text, encoding="utf-8")
            self._engines[h] = policy.PolicyEngine(d)
        return self._engines[h]

    def _table(self, text: str, sig: Signature) -> list[tuple[str, policy.Decision]]:
        key = (hashlib.sha256(text.encode()).hexdigest(), sig.action)
        if key not in self._tables:
            engine = self._engine(text)
            rows = []
            for role, (mcp, spec), (pii, in_case, ro) in itertools.product(
                self.roles, self.tools, self.contexts
            ):
                principal = SimpleNamespace(
                    agent_id="agent", case_id="case-1", accounts=None, read_only=ro,
                    chain=("orchestrator", "agent"), role=role,
                )  # fmt: skip
                acct = self.case_account if in_case else self.other_account
                ctx = {
                    "case_accounts": [self.case_account],
                    "accounts": [acct for _ in spec.account_args],
                    "args_contain_pii": pii,
                }
                label = (
                    f"role={role!r} tool={mcp} groups={list(spec.groups)} tags={list(spec.tags)} "
                    f"action={sig.action} args_contain_pii={pii} accounts_in_case={in_case} "
                    f"read_only={ro}"
                )
                rows.append(
                    (label, engine.evaluate(principal, sig.action, spec.resource(mcp), ctx))
                )
            self._tables[key] = rows
        return self._tables[key]

    def never_errors(self, policies: list[Policy], sig: Signature) -> dict[str, Verdict]:
        """One pass over the whole set: Cedar evaluates every policy and names each one that
        errors (``policyN``, N = its position in the joined text)."""
        out = {p.id: Verdict(True) for p in policies}
        for label, d in self._table(join(policies), sig):
            for err in d.errors:
                m = re.search(r"`policy(\d+)`", err)
                pid = policies[int(m.group(1))].id if m else "(unattributed)"
                if out.get(pid, Verdict(True)).holds:
                    out[pid] = Verdict(False, f"{label}: {err}")
        return out

    def always_denies(self, text: str, sig: Signature) -> Verdict:
        for label, d in self._table(text, sig):
            if d.allow:
                return Verdict(False, f"{label} is allowed ({', '.join(d.reasons)})")
        return Verdict(True)

    def implies(self, text1: str, text2: str, sig: Signature) -> Verdict:
        for (label, d1), (_, d2) in zip(
            self._table(text1, sig), self._table(text2, sig), strict=True
        ):
            if d1.allow and not d2.allow:
                return Verdict(False, f"{label} is allowed ({', '.join(d1.reasons)})")
        return Verdict(True)


def find_symcc(cedar: str | None = None, cvc5: str | None = None) -> tuple[str, str] | None:
    """(cedar, cvc5) paths when both are installed and the CLI has ``symcc``, else None."""
    cedar = cedar or os.environ.get("CEDAR") or shutil.which("cedar")
    cvc5 = cvc5 or os.environ.get("CVC5") or shutil.which("cvc5")
    if not cedar or not cvc5 or not Path(cvc5).exists():
        return None
    try:
        proc = subprocess.run([cedar, "symcc", "--help"], capture_output=True, timeout=30)
    except OSError:
        return None
    return (cedar, cvc5) if proc.returncode == 0 else None


def make_backend(kind: str, schema_text: str, workdir: Path, cedar=None, cvc5=None):
    if kind in ("auto", "symcc"):
        found = find_symcc(cedar, cvc5)
        if found:
            return SymccBackend(found[0], found[1], schema_text, workdir)
        if kind == "symcc":
            raise AnalysisError(
                "cedar symcc not available: install the experimental Cedar CLI and cvc5 "
                "(docs/cedar-analysis.md), or set CEDAR and CVC5"
            )
    return CedarpyBackend(schema_text, workdir)


# ---- checks --------------------------------------------------------------------------------------


@dataclass
class Result:
    check: str
    subject: str
    status: str  # pass | fail | warn | info
    detail: str = ""


def _guard(pid: str, condition: str) -> Policy:
    """A forbid that limits a check to the requests where ``condition`` holds."""
    text = f'@id("{pid}")\nforbid (principal, action, resource)\nunless {{ {condition} }};'
    return parse_policies(text)[0]


COMMS_CONDITION = 'resource.tags.contains("external") && resource.tags.contains("communication")'


def check_never_errors(pd: PolicyDir, backend) -> list[Result]:
    out = []
    sigs = schema_signatures(pd.schema_text)
    verdicts = {s: backend.never_errors(pd.policies, s) for s in sigs}
    extra = {pid for v in verdicts.values() for pid in v} - {p.id for p in pd.policies}
    if extra:
        out.append(Result("never-errors", ", ".join(sorted(extra)), "fail", "unattributed error"))
    for p in pd.policies:
        bad = [(s, verdicts[s][p.id]) for s in sigs if not verdicts[s][p.id].holds]
        if bad:
            s, v = bad[0]
            detail = f"can error for {s}; counterexample:\n{v.counterexample}"
            out.append(Result("never-errors", p.id, "fail", detail))
        else:
            out.append(Result("never-errors", p.id, "pass", f"{len(sigs)} signatures"))
    return out


def check_guarded(pd: PolicyDir, backend) -> list[Result]:
    out = []
    sigs = schema_signatures(pd.schema_text)
    comms_text = join([*pd.policies, _guard("analysis-domain-guard", COMMS_CONDITION)])
    for tool, spec in sorted(policy.GUARDED_TOOLS.items()):
        failures, proved = [], []
        for s in (s for s in sigs if s.action == spec.action):
            v = backend.always_denies(pd.text, s)
            (proved if v.holds else failures).append((f"action {s}", v))
        if "external" in spec.tags and "communication" in spec.tags:
            for s in sigs:
                v = backend.always_denies(comms_text, s)
                (proved if v.holds else failures).append((f"external+communication tool, {s}", v))
        if not proved and not failures:
            out.append(Result("guarded", tool, "fail", f"action {spec.action} not in schema"))
        elif failures:
            what, v = failures[0]
            out.append(Result("guarded", tool, "fail", f"allowed: {what}\n{v.counterexample}"))
        else:
            out.append(Result("guarded", tool, "pass", "; ".join(w for w, _ in proved)))
    return out


def check_domain(pd: PolicyDir, backend) -> list[Result]:
    """Advisory: are the guarded groups denied by group membership alone?"""
    out = []
    sigs = schema_signatures(pd.schema_text)
    for group in ADVISORY_GROUPS:
        text = join(
            [*pd.policies, _guard("analysis-domain-guard", f'resource in ToolGroup::"{group}"')]
        )
        bad = [(s, v) for s in sigs if not (v := backend.always_denies(text, s)).holds]
        if bad:
            s, v = bad[0]
            detail = (
                f"a tool in this group can be allowed ({s}); counterexample:\n{v.counterexample}"
            )
            out.append(Result("domain", f"ToolGroup::{group}", "warn", detail))
        else:
            out.append(Result("domain", f"ToolGroup::{group}", "pass", "denied for every action"))
    return out


def compare(
    new_text: str, old_text: str, schema_text: str, backend, narrowing: bool = True
) -> tuple[str, str]:
    """("widened", counterexample) | ("narrowed", example) | ("unchanged", "").

    With ``narrowing=False`` only widening is looked for ("unchanged" then means "not wider")."""
    sigs = schema_signatures(schema_text)
    for s in sigs:
        v = backend.implies(new_text, old_text, s)
        if not v.holds:
            return "widened", f"{s}: newly permitted request:\n{v.counterexample}"
    for s in sigs if narrowing else ():
        v = backend.implies(old_text, new_text, s)
        if not v.holds:
            return "narrowed", f"{s}: no longer permitted, e.g.:\n{v.counterexample}"
    return "unchanged", ""


def check_change_impact(pd: PolicyDir, baseline: Path, backend) -> list[Result]:
    try:
        base = load_dir(baseline, pd.schema_path)
    except AnalysisError as exc:
        raise AnalysisError(f"baseline {baseline}: {exc}") from exc
    kind, detail = compare(pd.text, base.text, pd.schema_text, backend)
    status = "fail" if kind == "widened" else "pass"
    msg = {
        "widened": "the policies permit requests the baseline did not; if intended, re-pin with "
        "--update-baseline in the same change and say why.\n",
        "narrowed": "narrower than the baseline (allowed).\n",
        "unchanged": "equivalent to the baseline",
    }[kind]
    schema_note = ""
    if (baseline / SCHEMA_FILE).exists() and (baseline / SCHEMA_FILE).read_text(
        encoding="utf-8"
    ) != pd.schema_text:
        schema_note = " (schema changed since the baseline; compared under the current schema)"
    return [Result("change-impact", f"{kind}{schema_note}", status, msg + detail)]


def mutants(pd: PolicyDir) -> list[tuple[str, str, list[Policy]]]:
    """(name, the check that must catch it, mutated policy list)."""
    out: list[tuple[str, str, list[Policy]]] = []
    for i, p in enumerate(pd.policies):
        rest = pd.policies[:i] + pd.policies[i + 1 :]
        if p.effect == "permit" and p.ast.get("conditions"):
            ast = {**p.ast, "conditions": []}
            widened = Policy(p.id, p.effect, _one_policy_text("m", ast), ast)
            out.append((f"drop the conditions of permit {p.id}", "change-impact", [*rest, widened]))
        elif p.effect == "forbid":
            out.append((f"delete forbid {p.id}", "change-impact?", rest))
    decision = parse_policies(
        '@id("mutant-case-lead-closes")\n'
        'permit (principal, action == Action::"close_alert", resource)\n'
        'when { principal.role == "case_lead" };'
    )[0]
    no_draft_only = [p for p in pd.policies if p.id != "draft-only"]
    out.append(
        ("replace draft-only with a close_alert permit", "guarded", [*no_draft_only, decision])
    )
    overflow = parse_policies(
        f'@id("mutant-overflow")\nforbid (principal, action, resource)\n'
        f"when {{ {INT_MAX} + 1 > 0 }};"
    )[0]
    out.append(("add a forbid that overflows", "never-errors", [*pd.policies, overflow]))
    return out


def check_mutation(pd: PolicyDir, backend, tmp_root: Path) -> list[Result]:
    out = []
    for n, (name, expect, pols) in enumerate(mutants(pd)):
        d = write_dir(tmp_root / f"mutant-{n:02d}", pols, pd.schema_text)
        mpd = load_dir(d)  # the mutated copy must still be a valid policy folder
        if expect.startswith("change-impact"):
            kind, detail = compare(mpd.text, pd.text, pd.schema_text, backend, narrowing=False)
            caught = kind == "widened"
            if expect.endswith("?") and not caught:
                out.append(
                    Result("mutation", name, "info", "not wider: redundant today (default deny)")
                )
                continue
        elif expect == "guarded":
            res = check_guarded(mpd, backend)
            caught = any(r.status == "fail" for r in res)
            detail = next((r.detail for r in res if r.status == "fail"), "")
        else:
            res = check_never_errors(mpd, backend)
            caught = any(r.status == "fail" for r in res)
            detail = next((r.detail for r in res if r.status == "fail"), "")
        check = expect.rstrip("?")
        if caught:
            first = detail.splitlines()[0] if detail else ""
            out.append(Result("mutation", name, "pass", f"caught by {check}: {first}"))
        else:
            out.append(Result("mutation", name, "fail", f"{check} did not catch it"))
    if not any(r.status == "pass" and "permit" in r.subject for r in out):
        out.append(Result("mutation", "permit widening", "fail", "no permit mutant was caught"))
    return out


def run(
    policies: Path = POLICY_DIR,
    baseline: Path = BASELINE_DIR,
    backend_kind: str = "auto",
    checks: Iterable[str] = CHECKS,
    cedar: str | None = None,
    cvc5: str | None = None,
) -> tuple[str, list[Result]]:
    checks = list(checks)
    unknown = set(checks) - set(CHECKS)
    if unknown:
        raise AnalysisError(f"unknown checks {sorted(unknown)}; choose from {CHECKS}")
    pd = load_dir(policies)
    with tempfile.TemporaryDirectory(prefix="cedar-analysis-") as tmp:
        tmp = Path(tmp)
        (tmp / "work").mkdir()
        backend = make_backend(backend_kind, pd.schema_text, tmp / "work", cedar, cvc5)
        results: list[Result] = []
        if "never-errors" in checks:
            results += check_never_errors(pd, backend)
        if "guarded" in checks:
            results += check_guarded(pd, backend)
        if "change-impact" in checks:
            results += check_change_impact(pd, Path(baseline), backend)
        if "mutation" in checks:
            results += check_mutation(pd, backend, tmp)
        if "domain" in checks:
            results += check_domain(pd, backend)
    return backend.name, results


def update_baseline(policies: Path = POLICY_DIR, baseline: Path = BASELINE_DIR) -> list[Path]:
    load_dir(policies)  # never pin a folder that does not validate
    baseline.mkdir(parents=True, exist_ok=True)
    for old in baseline.glob("*.cedar"):
        old.unlink()
    copied = []
    for f in [*sorted(policies.glob("*.cedar")), policies / SCHEMA_FILE]:
        copied.append(Path(shutil.copy2(f, baseline / f.name)))
    return copied


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--policies", type=Path, default=POLICY_DIR)
    p.add_argument("--baseline", type=Path, default=BASELINE_DIR)
    p.add_argument("--backend", choices=("auto", "symcc", "cedarpy"), default="auto")
    p.add_argument("--checks", default=",".join(CHECKS), help="comma list of " + ", ".join(CHECKS))
    p.add_argument("--cedar", help="cedar CLI path (default: $CEDAR, then PATH)")
    p.add_argument("--cvc5", help="cvc5 path (default: $CVC5, then PATH)")
    p.add_argument("--json", type=Path, help="also write the results as JSON here")
    p.add_argument("--update-baseline", action="store_true", help="copy --policies to --baseline")
    ns = p.parse_args(argv)
    try:
        if ns.update_baseline:
            for f in update_baseline(ns.policies, ns.baseline):
                print(f"pinned {f}")
            return 0
        checks = [c.strip() for c in ns.checks.split(",") if c.strip()]
        backend, results = run(ns.policies, ns.baseline, ns.backend, checks, ns.cedar, ns.cvc5)
    except (AnalysisError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    mode = "proof over unbounded inputs" if backend == "symcc" else "finite-space evaluation"
    print(f"backend: {backend} ({mode})")
    for r in results:
        print(f"{r.status.upper():5} {r.check:14} {r.subject}")
        if r.status in ("fail", "warn") and r.detail:
            print("      " + r.detail.replace("\n", "\n      "))
        elif r.check == "mutation" and r.detail:
            print("      " + r.detail.splitlines()[0])
    failed = [r for r in results if r.status == "fail"]
    print(f"{len(results)} results, {len(failed)} failed")
    if ns.json:
        ns.json.write_text(
            json.dumps({"backend": backend, "results": [asdict(r) for r in results]}, indent=2)
            + "\n",
            encoding="utf-8",
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
