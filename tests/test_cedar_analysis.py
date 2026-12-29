"""scripts/cedar_analysis.py (docs/cedar-analysis.md).

The cedarpy fallback tests always run. The SymCC tests run only when the experimental Cedar CLI
and cvc5 are installed (CI's cedar.yml installs both) and skip otherwise."""

import importlib.util
import shutil
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POLICIES = ROOT / "policies"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look the module up while the class is built
    spec.loader.exec_module(mod)
    return mod


ca = _load("cedar_analysis", ROOT / "scripts" / "cedar_analysis.py")
SYMCC = ca.find_symcc()
needs_symcc = pytest.mark.skipif(SYMCC is None, reason="cedar symcc + cvc5 not installed")


def _copy_policies(dest: Path) -> Path:
    dest.mkdir(parents=True)
    for f in [*POLICIES.glob("*.cedar"), POLICIES / ca.SCHEMA_FILE]:
        shutil.copy(f, dest / f.name)
    return dest


def _widen(d: Path) -> None:
    """Let the verifier read the analyst's preferences (a permit gains a role)."""
    f = d / "memory.cedar"
    old = '["case_lead", "report_writer"].contains(principal.role)'
    text = f.read_text()
    assert old in text
    f.write_text(
        text.replace(old, '["case_lead", "report_writer", "verifier"].contains(principal.role)')
    )


def _narrow(d: Path) -> None:
    """Drop the screening agent's permit."""
    f = d / "roles.cedar"
    text = f.read_text()
    start = text.index('@id("role-screening-agent")')
    end = text.index("};", start) + 2
    f.write_text(text[:start] + text[end:])


@pytest.fixture(scope="module")
def current():
    return ca.load_dir(POLICIES)


@pytest.fixture()
def fallback(current, tmp_path):
    return ca.CedarpyBackend(current.schema_text, tmp_path)


# ---- inputs --------------------------------------------------------------------------------------


def test_baseline_is_outside_policies_dir():
    # tests copy every entry of policies/ with shutil.copy, so no folder may live there
    assert not [p for p in POLICIES.iterdir() if p.is_dir()]
    assert (ca.BASELINE_DIR / ca.SCHEMA_FILE).exists()
    assert sorted(ca.BASELINE_DIR.glob("*.cedar"))


def test_schema_signatures(current):
    sigs = ca.schema_signatures(current.schema_text)
    assert {s.action for s in sigs} == set(ca.policy.ACTIONS)
    assert {(s.principal_type, s.action, s.resource_type) for s in sigs} == {
        ("Agent", a, "Tool") for a in ca.policy.ACTIONS
    } | {("Agent", "read", "File"), ("Agent", "write_draft", "File")}  # workspace files


def test_every_policy_is_split_with_its_id(current):
    ids = {p.id for p in current.policies}
    assert {"draft-only", "no-tipping-off", "case-scope", "role-verifier"} <= ids
    for p in current.policies:
        assert len(ca.parse_policies(p.text)) == 1


def test_templates_and_missing_ids_are_refused():
    with pytest.raises(ca.AnalysisError, match="templates"):
        ca.parse_policies('@id("t")\npermit (principal == ?principal, action, resource);')
    with pytest.raises(ca.AnalysisError, match="@id"):
        ca.parse_policies("permit (principal, action, resource);")


# ---- cedarpy fallback (always runs) --------------------------------------------------------------


def test_fallback_current_policies_pass(current, fallback):
    results = ca.check_never_errors(current, fallback) + ca.check_guarded(current, fallback)
    assert results and all(r.status == "pass" for r in results), [
        r for r in results if r.status != "pass"
    ]
    assert {r.subject for r in results if r.check == "guarded"} == set(ca.policy.GUARDED_TOOLS)


def test_fallback_change_impact_against_pinned_baseline(current, fallback):
    [r] = ca.check_change_impact(current, ca.BASELINE_DIR, fallback)
    assert r.status == "pass"


def test_fallback_change_impact_fails_on_widening(tmp_path):
    d = _copy_policies(tmp_path / "wide")
    _widen(d)
    _, [r] = ca.run(d, ca.BASELINE_DIR, "cedarpy", ["change-impact"])
    assert r.status == "fail" and r.subject.startswith("widened")
    assert "verifier" in r.detail and "memory_analyst_prefs" in r.detail


def test_fallback_change_impact_passes_on_narrowing(tmp_path):
    d = _copy_policies(tmp_path / "narrow")
    _narrow(d)
    _, [r] = ca.run(d, ca.BASELINE_DIR, "cedarpy", ["change-impact"])
    assert r.status == "pass" and r.subject.startswith("narrowed")


def test_fallback_mutants_are_caught(current, fallback, tmp_path):
    by_name = {name: (expect, pols) for name, expect, pols in ca.mutants(current)}
    # one widened permit
    expect, pols = by_name["drop the conditions of permit role-case-lead-draft"]
    kind, _ = ca.compare(ca.join(pols), current.text, current.schema_text, fallback, False)
    assert expect == "change-impact" and kind == "widened"
    # a decision permit in place of draft-only
    _, pols = by_name["replace draft-only with a close_alert permit"]
    mpd = ca.load_dir(ca.write_dir(tmp_path / "m1", pols, current.schema_text))
    assert any(r.status == "fail" for r in ca.check_guarded(mpd, fallback))
    # an erroring forbid
    _, pols = by_name["add a forbid that overflows"]
    mpd = ca.load_dir(ca.write_dir(tmp_path / "m2", pols, current.schema_text))
    bad = [r for r in ca.check_never_errors(mpd, fallback) if r.status == "fail"]
    assert [r.subject for r in bad] == ["mutant-overflow"]


def test_main_exit_codes_and_json(tmp_path, capsys):
    out = tmp_path / "r.json"
    assert ca.main(["--backend", "cedarpy", "--checks", "guarded", "--json", str(out)]) == 0
    assert '"backend": "cedarpy"' in out.read_text()
    d = _copy_policies(tmp_path / "wide")
    _widen(d)
    assert ca.main(["--backend", "cedarpy", "--checks", "change-impact", "--policies", str(d)]) == 1
    assert ca.main(["--checks", "nope"]) == 2
    assert "widened" in capsys.readouterr().out


def test_update_baseline(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    (base / "stale.cedar").write_text("// old file\n")
    copied = ca.update_baseline(POLICIES, base)
    assert not (base / "stale.cedar").exists()
    assert {f.name for f in copied} == {f.name for f in POLICIES.iterdir() if f.is_file()}


# ---- SymCC output parsing (fake CLI, always runs) ------------------------------------------------


def _fake_cli(tmp_path: Path, output: str, code: int = 0) -> str:
    p = tmp_path / "cedar"
    p.write_text(f"#!/bin/sh\ncat <<'EOF'\n{output}\nEOF\nexit {code}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.mark.parametrize(
    ("output", "code", "holds"),
    [
        ("✓ Policy set always denies: VERIFIED", 0, True),
        (
            "✗ Policy set always denies: DOES NOT HOLD\n  Counterexample found:\nprincipal: x",
            0,
            False,
        ),
        ("something else", 0, None),  # unparsable output fails closed
        ("✓ Policy set always denies: VERIFIED", 1, None),  # non-zero exit fails closed
    ],
)
def test_symcc_verdict_parsing(tmp_path, current, output, code, holds):
    backend = ca.SymccBackend(
        _fake_cli(tmp_path, output, code), "cvc5", current.schema_text, tmp_path
    )
    sig = ca.schema_signatures(current.schema_text)[0]
    if holds is None:
        with pytest.raises(ca.AnalysisError):
            backend.always_denies(current.text, sig)
    else:
        v = backend.always_denies(current.text, sig)
        assert v.holds is holds
        assert holds or v.counterexample == "principal: x"


# ---- real SymCC (skips without the tools) --------------------------------------------------------


@needs_symcc
def test_symcc_current_policies_pass():
    backend, results = ca.run(backend_kind="symcc")
    assert backend == "symcc"
    failed = [r for r in results if r.status == "fail"]
    assert not failed, failed
    checks = {r.check for r in results}
    assert {"never-errors", "guarded", "change-impact", "mutation"} <= checks
    # every permit mutant is caught
    permit_mutants = [r for r in results if r.check == "mutation" and "permit" in r.subject]
    assert permit_mutants and all(r.status == "pass" for r in permit_mutants)


@needs_symcc
def test_symcc_change_impact_fails_on_widening(tmp_path):
    d = _copy_policies(tmp_path / "wide")
    _widen(d)
    _, [r] = ca.run(d, ca.BASELINE_DIR, "symcc", ["change-impact"])
    assert r.status == "fail" and 'role: "verifier"' in r.detail


@needs_symcc
def test_symcc_change_impact_passes_on_narrowing(tmp_path):
    d = _copy_policies(tmp_path / "narrow")
    _narrow(d)
    _, [r] = ca.run(d, ca.BASELINE_DIR, "symcc", ["change-impact"])
    assert r.status == "pass" and r.subject.startswith("narrowed")
