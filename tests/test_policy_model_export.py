"""scripts/export_policy_model.py and the Lean proofs over its output (docs/lean-proofs.md).

The checked-in lean/AmlPolicy/Generated.lean must equal a fresh export of policies/*.cedar, so
the Lean theorems can't drift from the policies. `lake build` (which checks every theorem) runs
when the Lean toolchain is installed and is skipped otherwise."""

import importlib.util
import itertools
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from aml_triage.core import policy

ROOT = Path(__file__).resolve().parents[1]
LEAN_DIR = ROOT / "lean"
GENERATED = LEAN_DIR / "AmlPolicy" / "Generated.lean"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


export = _load("export_policy_model", ROOT / "scripts" / "export_policy_model.py")


@pytest.fixture(scope="module")
def table():
    return export.build_table()[1]


def test_generated_file_matches_policies():
    fresh = export.render()
    assert GENERATED.read_text(encoding="utf-8") == fresh, (
        "lean/AmlPolicy/Generated.lean is stale: run "
        "`uv run python scripts/export_policy_model.py`, then `lake build` in lean/"
    )


def test_export_is_deterministic():
    assert export.render() == export.render()


def test_check_flag(tmp_path, capsys):
    out = tmp_path / "Generated.lean"
    assert export.main(["--out", str(out), "--check"]) == 1
    assert export.main(["--out", str(out)]) == 0
    assert export.main(["--out", str(out), "--check"]) == 0
    out.write_text(out.read_text() + "-- edited\n")
    assert export.main(["--out", str(out), "--check"]) == 1


def test_space_covers_every_role_and_tool():
    roles = [c for _, c in export.roles()]
    assert set(roles) == set(policy.ROLES) | {"", export.OTHER_ROLE[1]}
    names = {lean for lean, _, _ in export.tools()}
    assert set(policy.TOOL_CATALOG) <= names
    assert set(policy.GUARDED_TOOLS) <= names
    assert export.UNKNOWN in names
    assert len(names) == len(export.tools())  # Lean constructor names are unique


CALLS = list(itertools.product((False, True), repeat=3))


@pytest.mark.parametrize(
    "row",
    [
        [True] * 8,
        [False] * 8,
        [not c[2] for c in CALLS],  # !readOnly
        [c[1] and not c[2] for c in CALLS],  # inCase && !readOnly
        [c[0] != c[1] for c in CALLS],  # not a cube: explicit disjunction
    ],
)
def test_formula_is_exact(row):
    """The Lean expression emitted for a row evaluates to that row in every context."""
    f = export.formula(row, export.CALL_FIELDS)
    for ctx, expected in zip(CALLS, row, strict=True):
        env = dict(zip(export.CALL_FIELDS, ctx, strict=True))
        py = f.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
        py = py.replace("c.", "").replace("true", "True").replace("false", "False")
        assert eval(py, {}, env) is expected, (f, ctx)


def test_every_row_factors_into_call_and_env(table):
    """permitted = base(call) && gate(env) holds on all 256 contexts of every row (factor raises
    otherwise), and a row that does not factor is refused."""
    for row in table.values():
        base, gate = export.factor(row)
        assert len(base) == 8 and len(gate) == 32
    ctxs = export.contexts()
    # permitted when (PII) or (tainted), not a product of a call part and an env part
    bad = [c[0] or c[3] for c in ctxs]
    with pytest.raises(ValueError, match="factor"):
        export.factor(bad)


def test_table_agrees_with_role_tools(table):
    """Sanity link to the Python side: in the ordinary context (no PII, accounts in case,
    writable token) each role's catalog tools are exactly policy.ROLE_TOOLS."""
    benign = export.contexts().index((False, True, False, False, True, False, False, False))
    for lrole, crole in export.roles():
        allowed = {
            lean
            for lean, _, _ in export.tools()
            if lean in policy.TOOL_CATALOG and table[(lrole, lean)][benign]
        }
        listed = set(policy.ROLE_TOOLS.get(crole, ()))
        assert allowed == listed & set(policy.TOOL_CATALOG), crole
        # skill tools (routed per call): the index and the role's own group iff the role lists them
        has_skills = policy.SKILL_TOOLS <= listed
        assert table[(lrole, "skill_list")][benign] is has_skills, crole
        if has_skills:
            assert table[(lrole, f"skill_get_{crole}")][benign], crole


def test_space_has_the_swarm3_tools():
    names = {lean: (mcp, spec) for lean, mcp, spec in export.tools()}
    assert {"ws_read", "ws_write", "vendor_screen", "skill_list", "skill_get_playbooks"} <= set(
        names
    )
    assert {lean for lean, (mcp, _) in names.items() if mcp == "skill_get"} == {
        f"skill_get_{r}" for r in export.skills_mod.SKILL_ROLES
    } | {"skill_get_playbooks"}
    assert names["vendor_screen"][1].tags == ("vendor",)


def _lake() -> str | None:
    found = shutil.which("lake")
    if found:
        return found
    home = Path(os.path.expanduser("~/.elan/bin/lake"))
    return str(home) if home.exists() else None


@pytest.mark.skipif(_lake() is None, reason="Lean toolchain (lake) not installed")
def test_lake_build_checks_the_theorems():
    proc = subprocess.run(
        ["nice", "-n", "10", _lake(), "build"],
        cwd=LEAN_DIR,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
