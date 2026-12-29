"""Health-check runner with the fake SDK through the real graph engine (gateway, tokens, Cedar,
audit and memory are real; only the model is scripted). No real model runs.

Covers: records and resume, --limit, label isolation (nothing from the grading file reaches a
prompt, a case directory or a run record), model per role, the usage stops, infra failures, and
the manifest pin.
"""

from __future__ import annotations

import functools
import itertools
import json
from pathlib import Path

import anyio
import pytest
from claude_agent_sdk import RateLimitEvent, RateLimitInfo
from test_assistant_fakes import ALERT_TX, TXS, FakeCase, FakeSDK, default_scripts, lookup

from aml_triage.core import identity
from aml_triage.evals.quality import report as P
from aml_triage.evals.quality import runner as R
from aml_triage.evals.quality import sample as S

ALERTS = [4242, 5353]
SENTINEL = "SENTINEL-GRADING-ONLY-7f3a"
# label strings that must never appear in what agents see or in the case files
LABEL_STRINGS = (
    "is_laundering",
    "attempt_id",
    "pattern_tx_ids",
    "visible_pattern_tx_ids",
    "expected_typology",
    "FAN-OUT",
    SENTINEL,
)


@pytest.fixture()
def keys(tmp_path):
    return tmp_path / "keys"


@pytest.fixture()
def authority(keys):
    return identity.Authority(keys, require_signed_hops=True)


def write_sample(d: Path) -> tuple[Path, Path]:
    sample = {"kind": S.SAMPLE_KIND, "seed": 1, "request": {}, "n_alerts": 2, "alert_ids": ALERTS}
    grading = {
        "kind": S.GRADING_KIND,
        "sample_sha256": S.sample_hash(sample),
        "note": SENTINEL,
        "alerts": {
            "4242": {
                "alert_id": 4242,
                "alert_tx_id": ALERT_TX,
                "is_laundering": 1,
                "pattern": "FAN-OUT",
                "expected_typology": "fan-out",
                "attempt_id": 9,
                "pattern_tx_ids": [1, 2, 3, 4],
                "visible_pattern_tx_ids": [1, 2, 3],
                "sentinel": SENTINEL,
            },
            "5353": {
                "alert_id": 5353,
                "alert_tx_id": ALERT_TX,
                "is_laundering": 0,
                "pattern": None,
                "expected_typology": None,
                "attempt_id": None,
                "pattern_tx_ids": [],
                "visible_pattern_tx_ids": [],
                "sentinel": SENTINEL,
            },
        },
    }
    d.mkdir(parents=True, exist_ok=True)
    sp, gp = d / "sample.json", d / "grading.json"
    sp.write_text(json.dumps(sample))
    gp.write_text(json.dumps(grading))
    return sp, gp


def factory(authority, keys, sdk):
    """The runner's real ``build_engine`` with the fake SDK and fake cases."""
    names = (f"case-hc-{a}{b}" for a, b in itertools.product("abcdefgh", repeat=2))
    return functools.partial(
        R.build_engine,
        query_fn=sdk,
        config_overrides={"key_dir": keys, "tracing_global": False},
        open_case=lambda alert_id: FakeCase(
            case_id=next(names), alert_id=alert_id, alert=dict(TXS[ALERT_TX])
        ),
        authority=authority,
        lookup_factory=lambda case: lookup,
    )


def cfg_for(tmp_path, sp, **kw) -> R.HealthRunConfig:
    kw.setdefault("repeats", 2)
    return R.HealthRunConfig(sample=sp, run_dir=tmp_path / "run", **kw)


def batch(cfg, fac, logs=None):
    return anyio.run(
        lambda: R.run_batch(cfg, fac, log=(logs.append if logs is not None else lambda s: None))
    )


def test_runs_records_resumes_and_grades(tmp_path, authority, keys):
    sp, gp = write_sample(tmp_path / "s")
    sdk = FakeSDK(authority, default_scripts())
    cfg = cfg_for(tmp_path, sp, limit=3)
    st = batch(cfg, factory(authority, keys, sdk))
    assert st["recorded"] == 3 and st["remaining_before"] == 4 and st["stopped"] is None
    recs = [json.loads(x) for x in cfg.runs_path.read_text().splitlines()]
    # repeat is the outer loop: a full pass before any repeat
    assert [(r["alert_id"], r["repeat"]) for r in recs] == [(4242, 0), (5353, 0), (4242, 1)]
    o = recs[0]["outcome"]
    assert o["typology"] == "fan-out" and o["citations"] == [1, 2]
    assert o["checker_ok"] is True and o["n_citations_pass"] == 2
    assert o["duty_check"]["duties_checked"] is True
    assert set(o["retrieved_tx_ids"]) >= {1, 2, 3}
    assert {a["role"] for a in o["agents"]} == {
        "case_lead",
        "transaction_analyst",
        "pattern_specialist",
        "report_writer",
        "verifier",
    }
    assert len({r["case_id"] for r in recs}) == 3  # every run is a fresh case
    for r in recs:  # memory per case: repeats never share memory
        assert (Path(r["case_dir"]) / "memory").is_dir()
    # resume: only the missing run is done
    cfg.limit = None
    st = batch(cfg, factory(authority, keys, sdk))
    assert st["planned"] == 1 and st["recorded"] == 1
    st = batch(cfg, factory(authority, keys, sdk))
    assert st["planned"] == 0 and st["recorded"] == 0
    assert len(cfg.runs_path.read_text().splitlines()) == 4
    # grade offline
    rep = P.grade(cfg.run_dir, gp)
    assert rep["n_runs"] == 4 and rep["n_alerts_complete"] == 2
    assert rep["laundering"]["typology_correct"]["pass^2"] == 1.0
    assert rep["laundering"]["evidence_recall_cited"]["mean"] == 1.0  # {1, 2} of visible {1, 2}
    assert rep["laundering"]["citation_faithfulness"]["mean"] == 1.0
    # the fake lead says low priority: right for the clean alert, wrong for the laundering one
    assert rep["clean"]["recommendation_correct"]["pass^2"] == 1.0
    assert rep["laundering"]["recommendation_correct"]["pass@1"] == 0.0
    _, md = P.write(rep, cfg.run_dir)
    assert "Health check: run" in md.read_text()


def test_labels_never_reach_agents_case_dirs_or_records(tmp_path, authority, keys):
    sp, gp = write_sample(tmp_path / "s")
    sdk = FakeSDK(authority, default_scripts())
    cfg = cfg_for(tmp_path, sp, repeats=1)
    batch(cfg, factory(authority, keys, sdk))
    assert len(sdk.records) >= 5
    for rec in sdk.records:  # every prompt and system prompt any agent was given
        seen = rec.prompt + "\n" + str(rec.options.system_prompt)
        for s in LABEL_STRINGS:
            assert s not in seen, (rec.role, s)
    files = [p for p in cfg.run_dir.rglob("*") if p.is_file() and p.suffix != ".sqlite"]
    assert any(p.name == "report.json" for p in files)
    for p in files:  # case dirs, transcripts, ledgers, audit log, runs.jsonl, manifest
        text = p.read_text(errors="ignore")
        for s in LABEL_STRINGS:
            assert s not in text, (p, s)
    db = (cfg.cases_root / "workflow.sqlite").read_bytes()
    for s in LABEL_STRINGS:
        assert s.encode() not in db
    # the runner refuses the grading file as its sample
    bad = cfg_for(tmp_path / "x", gp)
    with pytest.raises(ValueError, match="not a health-check sample"):
        batch(bad, factory(authority, keys, sdk))


def test_model_per_role(tmp_path, authority, keys):
    sp, _ = write_sample(tmp_path / "s")
    sdk = FakeSDK(authority, default_scripts())
    cfg = cfg_for(
        tmp_path,
        sp,
        repeats=1,
        limit=1,
        model_per_role={"verifier": "sonnet", "report_writer": "opus"},
    )
    batch(cfg, factory(authority, keys, sdk))
    models = {(r.role, r.options.model) for r in sdk.records}
    assert models == {
        ("case_lead", "haiku"),
        ("transaction_analyst", "haiku"),
        ("pattern_specialist", "haiku"),
        ("report_writer", "opus"),
        ("verifier", "sonnet"),
    }
    rec = json.loads(cfg.runs_path.read_text().splitlines()[0])
    assert rec["models_by_role"]["verifier"] == "sonnet"
    assert rec["models_by_role"]["case_lead"] == "haiku"
    man = json.loads((cfg.run_dir / R.MANIFEST_FILE).read_text())
    assert man["model_per_role"] == {"report_writer": "opus", "verifier": "sonnet"}
    assert set(man["prompt_sha256"]) == {
        "case_lead",
        "transaction_analyst",
        "pattern_specialist",
        "report_writer",
        "verifier",
    }


def test_parse_model_per_role():
    assert R.parse_model_per_role(["verifier=sonnet,report_writer=opus", "case_lead=haiku"]) == {
        "verifier": "sonnet",
        "report_writer": "opus",
        "case_lead": "haiku",
    }
    with pytest.raises(ValueError, match="unknown roles"):
        R.parse_model_per_role(["boss=opus"])
    with pytest.raises(ValueError, match="role=model"):
        R.parse_model_per_role(["verifier"])


class RateLimitedSDK(FakeSDK):
    """The fake SDK plus one rate-limit event per run, right after init."""

    def __init__(self, *a, util: float, status: str = "allowed", **kw):
        super().__init__(*a, **kw)
        self.util, self.status = util, status

    async def _run(self, prompt, options):
        first = True
        async for m in super()._run(prompt, options):
            yield m
            if first:
                first = False
                info = RateLimitInfo(
                    status=self.status,
                    rate_limit_type="five_hour",
                    utilization=self.util,
                    raw={
                        "unifiedWindows": {
                            "five_hour": {"utilization": self.util},
                            "seven_day": {"utilization": 0.1},
                        }
                    },
                )
                yield RateLimitEvent(info, uuid="u", session_id="s")


def test_stops_after_a_run_at_high_utilisation(tmp_path, authority, keys):
    sp, _ = write_sample(tmp_path / "s")
    sdk = RateLimitedSDK(authority, default_scripts(), util=0.96)
    cfg = cfg_for(tmp_path, sp)
    st = batch(cfg, factory(authority, keys, sdk))
    assert st["recorded"] == 1 and "utilisation" in st["stopped"]
    rec = json.loads(cfg.runs_path.read_text().splitlines()[0])
    assert rec["outcome"]["utilization"]["five_hour"] == 0.96
    # below the threshold: no stop
    sdk = RateLimitedSDK(authority, default_scripts(), util=0.5)
    cfg2 = cfg_for(tmp_path / "b", sp, limit=2)
    st = batch(cfg2, factory(authority, keys, sdk))
    assert st["recorded"] == 2 and st["stopped"] is None


def test_usage_limit_rejection_stops_without_recording(tmp_path, authority, keys):
    sp, _ = write_sample(tmp_path / "s")
    sdk = RateLimitedSDK(authority, default_scripts(), util=1.0, status="rejected")
    cfg = cfg_for(tmp_path, sp)
    logs: list[str] = []
    st = batch(cfg, factory(authority, keys, sdk), logs)
    assert st["recorded"] == 0 and st["stopped"].startswith("UsageLimitError")
    assert not cfg.runs_path.exists() or cfg.runs_path.read_text() == ""
    assert any("resume" in s for s in logs)


def test_api_key_source_stops(tmp_path, authority, keys):
    sp, _ = write_sample(tmp_path / "s")
    sdk = FakeSDK(authority, default_scripts(), api_key_source="ANTHROPIC_API_KEY")
    cfg = cfg_for(tmp_path, sp)
    st = batch(cfg, factory(authority, keys, sdk))
    assert st["recorded"] == 0 and st["stopped"].startswith("CleanRunError")


class BrokenEngine:
    def __init__(self):
        self.n = 0

    async def start(self, alert_id):
        self.n += 1
        raise RuntimeError("gateway crashed")


def test_infra_failures_are_not_recorded_and_three_in_a_row_stop(tmp_path):
    sp, _ = write_sample(tmp_path / "s")
    eng = BrokenEngine()
    cfg = cfg_for(tmp_path, sp, repeats=3)
    st = batch(cfg, lambda c: eng)
    assert eng.n == 3 and st["failed"] == 3 and "3 failures in a row" in st["stopped"]
    assert not cfg.runs_path.exists()


def test_resume_with_other_settings_is_refused(tmp_path):
    sp, _ = write_sample(tmp_path / "s")
    cfg = cfg_for(tmp_path, sp, limit=0)
    assert batch(cfg, lambda c: BrokenEngine())["stopped"] is None
    cfg2 = cfg_for(tmp_path, sp, limit=0, model="sonnet")
    st = batch(cfg2, lambda c: BrokenEngine())
    assert "different settings" in st["stopped"] and "model" in st["stopped"]


def test_role_of_reads_the_gateway_agent_id():
    class Opts:
        mcp_servers = {
            "aml": {"args": ["-m", "aml_triage.core.gateway", "--agent-id", "verifier:3", "--x"]}
        }

    assert R.role_of(Opts()) == "verifier"
    assert R.role_of(object()) is None


def test_script_parses():
    import importlib.util

    p = Path(__file__).resolve().parents[1] / "scripts" / "health_check.py"
    spec = importlib.util.spec_from_file_location("health_check_script", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ns = mod.parse_args(
        [
            "run",
            "--sample",
            "s.json",
            "--run-dir",
            "r",
            "--model-per-role",
            "verifier=sonnet",
            "--limit",
            "5",
        ]
    )
    assert ns.repeats == 3 and ns.limit == 5 and ns.stop_at_utilization == 0.95
    assert mod.parse_args(["sample"]).seed == S.SEED
