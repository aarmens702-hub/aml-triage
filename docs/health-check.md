# Product health check (architecture-v3 piece #7)

A code-graded eval of investigation quality, used to compare prompts and models (piece #8:
model per role). This is a product health check, not a paper or a pre-registered study. It follows
recommendation 1 of `docs/research/agents-meta-2026.md`: code graders against the IBM pattern
labels, K repeats reported as pass^k, and an LLM judge only for narrative quality, off by default.

| File | What it is |
| - | - |
| `src/aml_triage/evals/quality/sample.py` | Sample builder: `sample.json` (alert ids only) and `grading.json` (labels, offline) |
| `src/aml_triage/evals/quality/runner.py` | Serial, resumable runner through `GraphEngine`; model per role via `OrchestratorConfig.model_per_role` |
| `src/aml_triage/evals/quality/metrics.py` | Per-run grades, pass^k, per-typology breakdown, cost per agent, paired differences |
| `src/aml_triage/evals/quality/report.py` | Grading, `report.json` + `report.md`, comparison of two runs, judge hook |
| `scripts/health_check.py` | CLI: `sample`, `run`, `grade`, `compare` |
| `tests/test_health_check.py` | 13 tests: sample builder, metric math, report, comparison, judge hook |
| `tests/test_health_check_runner.py` | 10 tests with the fake SDK through the real graph engine |

No new dependencies.

## Running it

```bash
cd aml-triage
# 1. sample: 40 laundering alerts (5 per typology) + 20 non-laundering alerts from the ML queue
nice -n 10 uv run python scripts/health_check.py sample --n-laundering 40 --n-clean 20 \
    --out-dir outputs/health/sample-s29
# 2. a short usage check first, then the whole run (same command resumes)
nice -n 10 uv run python scripts/health_check.py run --sample outputs/health/sample-s29/sample.json \
    --run-dir outputs/health/runs/haiku-base --repeats 3 --limit 5
nice -n 10 uv run python scripts/health_check.py run --sample outputs/health/sample-s29/sample.json \
    --run-dir outputs/health/runs/haiku-base --repeats 3
# 3. grade offline (the only step that opens grading.json)
nice -n 10 uv run python scripts/health_check.py grade --run-dir outputs/health/runs/haiku-base \
    --grading outputs/health/sample-s29/grading.json
# 4. a second configuration on the same sample, then the comparison (B minus A)
nice -n 10 uv run python scripts/health_check.py run --sample outputs/health/sample-s29/sample.json \
    --run-dir outputs/health/runs/sonnet-verifier --repeats 3 --model-per-role verifier=sonnet
nice -n 10 uv run python scripts/health_check.py grade --run-dir outputs/health/runs/sonnet-verifier \
    --grading outputs/health/sample-s29/grading.json
nice -n 10 uv run python scripts/health_check.py compare outputs/health/runs/haiku-base \
    outputs/health/runs/sonnet-verifier --out outputs/health/compare-base-vs-sonnet-verifier
```

`sample` options: `--seed` (default 29), `--max-ts` (default `2022-09-11 00:00`, the same tail cut
as the headroom sample; `none` turns it off), `--exclude <id files>` (for example the alerts a
prompt was tuned on), `--force`. `run` options: `--model` (default `haiku`), `--model-per-role
role=model[,role=model]` (repeatable), `--limit`, `--stop-at-utilization` (default 0.95),
`--label`. `grade` options: `--k` (default: the run's repeats), `--out`, `--judge`,
`--judge-kappa`.

The sample builder runs in about a second at about 170 MB on HI-Small (checked 2026-12-29: 40 + 20
alerts, 5 per typology, median 11.5 pattern transactions per alert, 5.5 of them visible at the
alert's time).

## Time estimate

At about 3 minutes per real graph run (docs/assistant.md measured about 2 minutes wall per case on
2026-12-14; the graph adds the duty check and checkpoints):

| Alerts | K = 1 | K = 3 (pass^3) |
| - | - | - |
| 100 | 100 runs = **5 h** | 300 runs = **15 h** |
| 60 (40 + 20, the suggested start) | 60 runs = 3 h | 180 runs = 9 h |

Runs are serial (one at a time, for the 8 GB laptop). The repeat index is the outer loop, so a
stopped batch always has one full pass before any repeat, and `grade` works on a partial run
(`n_alerts_complete` says how many alerts have all K repeats; pass^k uses only those). List-price
cost was about $0.03 per case on Haiku (an estimate from the SDK, not billed on the
subscription). Check `utilization` in the first 5 records before a long run.

## The sample (`sample.py`)

- **Laundering**: true positives in `outputs/alerts.parquet` (the ML queue: test-split alerts at
  the 90%-recall threshold) whose `typology` is not null, spread evenly over the 8 IBM typologies.
  A typology with too few alerts gives what it has and the rest is shared among the others.
  Within a typology, alerts from different attempts come first, so one large attempt cannot fill
  the quota. Laundering alerts outside any pattern are never drawn (nothing to grade typology on).
- **Non-laundering**: `is_laundering = 0` alerts from the same queue, drawn uniformly.
- Fixed seed; candidates sorted by `edge_id` before every draw; one generator used in a fixed
  order, so the same seed and data give the same sample.
- `sample.json`: the alert ids in a seeded random order (position says nothing about the class),
  the seed and the request. No labels.
- `grading.json` (mode 0600): per alert the label, the pattern name, the expected typology label
  (`prompt.PATTERN_TO_LABEL`, so `STACK` is `stacked-layering`), the attempt, and the pattern's
  transactions mapped offline to opaque `tx_id`s through `agent_tx_map.parquet`:
  `pattern_tx_ids` (all) and `visible_pattern_tx_ids` (timestamp <= the alert's, the tools'
  past-only cutoff). It also pins the sample's hash; `grade` refuses a grading file for another
  sample.

## Labels never reach agents

- The runner reads `sample.json` through `load_sample`, which refuses any file that has a label
  key anywhere (`is_laundering`, `typology`, `attempt_id`, `pattern_tx_ids`, ...) or a different
  `kind`, so passing `grading.json` by mistake fails before anything runs. The runner never opens
  the grading file.
- Cases are opened by the normal `open_case` (alert id only; whitelisted alert fields; opaque case
  ids). Case dirs live under `<run_dir>/cases/`, away from the sample folder.
- Records in `runs.jsonl` hold only what the case produced (`extract`): recommendation, typology
  views, citations, checker result, duty check, ledger tx ids, per-agent stats, utilisation.
- Tested (`test_labels_never_reach_agents_case_dirs_or_records`): the grading file carries a
  sentinel string. After a run, neither the sentinel nor any label key nor the uppercase pattern
  name appears in any prompt or system prompt an agent got, in any file under the run dir (case
  dirs, transcripts, ledgers, audit log, handoffs, reports, `runs.jsonl`, the manifest), or in the
  checkpoint database.

## The runner (`runner.py`)

Same subscription rules as `agent/runner.py` and `assistant/sdk_runner.py`:

| Rule | How |
| - | - |
| No API key | `GraphEngine` runs each case in `clean_environment()`; `sdk_runner` stops on `apiKeySource != "none"` (`CleanRunError`); the runner also stops if any recorded agent shows another key source |
| Never bare | `sdk_runner.build_options` refuses bare mode; nothing here adds CLI flags |
| Usage limit | a `rejected` rate-limit event (`UsageLimitError`) stops the batch; that run is not recorded |
| Utilisation | after each recorded run, any window (`five_hour`, `seven_day`, ...) at or above `--stop-at-utilization` (0.95) on any agent stops the batch |
| Resume | one line per finished (alert, repeat); the same command skips them. An unfinished run is redone from a fresh case. Three failures in a row stop the batch |
| Settings pin | `manifest.json` pins sample hash, model, overrides, repeats, max turns and the prompt hashes; resuming a run dir with other settings is refused (use a new `--run-dir`) |
| Independence | `memory_per_case=True`: no memory note or episode from one run (or an earlier repeat of the same alert) reaches another |
| Review | `review="none"`: the graph never interrupts |

**Model per role.** `--model-per-role` goes to `OrchestratorConfig.model_per_role`, which the
orchestrator reads where each agent run's model is chosen (`Orchestrator.model_for`), the same
setting `scripts/investigate.py --model-per-role` uses. Unknown roles are refused. The rest of
the run is the orchestrator's. The manifest and each record carry `models_by_role`; per-agent
`model` in the report is the model the CLI's init message reported.

**Prompt hashes.** The manifest records, per role, the sha256 of the system prompt plus the
output schema, and the comparison lists the roles whose hash changed, so a prompt change is
visible next to its effect.

## Metrics (`metrics.py`)

Per run, graded in code against the alert's grading entry:

| Metric | Definition | On |
| - | - | - |
| `typology_correct` | `report.typology` (the final draft's) == the pattern's label. Each agent's own view (`typology_views`) is graded too | laundering |
| `evidence_recall_cited` | cited ids ∩ visible pattern tx / visible pattern tx, **excluding the alert** (every case gets it) | laundering |
| `evidence_recall_retrieved` | the same with every tx id the case's tool ledgers returned (`ledger/*.jsonl`, the duty check excluded) | laundering |
| `evidence_precision` | cited ids in the pattern (alert included) / cited ids | laundering |
| `citation_faithfulness` | cited ids the deterministic checker passed / cited ids (final draft; `verification.citations`) | all |
| `citations_ok` | final check passed, at least one citation, every citation passed | all |
| `recommendation_correct` | `escalate_for_review` for laundering, `low_priority_for_review` for non-laundering | all |
| `duty_checked` | the mandatory `reporting_obligations` check ran and returned (`obligations.duties_checked`) | all |
| `case_pass` | laundering: typology right, escalated, citations ok, duty checked. Non-laundering: low priority, citations ok, duty checked | all |
| cost, turns, wall | per agent role (per run and summed per case) and per case, from `report.agents` | all |

Across repeats:

- **pass@1**: each alert's success rate, averaged over alerts.
- **pass^k**: the chance that all k repeats succeed, estimated per alert as C(c, k) / C(n, k)
  from c successes in n >= k runs (the τ-bench estimator), averaged over alerts. With n = k it is
  1 when every repeat passed and 0 otherwise.
- Continuous metrics are averaged per alert first, then over alerts.
- **95% intervals**: a percentile bootstrap over alerts (1000 resamples, fixed seed). Alerts, not
  runs, are resampled, because repeats of one alert are not independent.
- **Flip rates**: the share of alerts whose recommendation (or typology) differs across repeats.
- **Breakdowns**: per typology (and `CLEAN`), typology confusion (expected × the draft's), typology
  accuracy per agent view, recommendation × label, recommendation source counts.

Grading choices:

- `low_priority_for_review` counts as right for non-laundering alerts even though the fail-safes
  (top-decile triage, open duties, open issues) escalate many of them on purpose. So the non-laundering
  recommendation rate measures the whole product, fail-safes included. `recommendation.by_source`
  shows which rule decided.
- A run with no draft has no citations: `citations_ok` is false and faithfulness is not
  counted (`None`), so faithfulness is "of what was cited".
- Pattern transactions after the alert's timestamp are left out of recall: no tool can return
  them (past-only). `grading.json` keeps them, for later use.

## Report and comparison (`report.py`)

`grade` writes `report.json` (every number, `per_alert`, and the graded `runs`) and `report.md`
(headline table with pass@1 and pass^k with intervals, evidence and faithfulness, flip rates, by
typology, typology by agent and confusion, recommendation vs label, cost/turns/time per agent,
prompt hashes) into the run dir, or `--out`.

`compare A B` writes `comparison.json` and `comparison.md`: every headline and continuous metric
side by side, and when both runs used the same sample, B minus A **paired over the alerts graded
in both** with a paired bootstrap interval; cost per case and per agent; the roles whose prompt
changed. With different samples only the two summaries are shown.

**Narrative judge (off by default).** `--judge module:function` loads
`function(narrative, context) -> {"score": 1-5 or None}`; `None` means "Unknown". The context
holds the draft's typology and cited ids, never a label, and a judge that raises gives a `None`
score without stopping the grading. The report marks the scores **uncalibrated** unless
`--judge-kappa` is given: calibrate the judge first against about 40 cases you label yourself
(Cohen's kappa, with an "Unknown" option, agents-meta-2026 §3). No judge is included; the hook
is there for when one is calibrated.

## Tests

`nice -n 10 uv run pytest tests/test_health_check.py tests/test_health_check_runner.py` (23 tests,
about 6 s). The runner tests use `test_assistant_fakes.FakeSDK` through the runner's own
`build_engine` (the real `GraphEngine`, gateway, tokens, Cedar, audit and memory server; only the
model is scripted):

- records, repeat-outer order, a fresh case and its own memory per run, `--limit`, resume (twice:
  the missing run, then nothing), offline grading of the result;
- label isolation (above), and the grading file refused as a sample;
- model per role: each role's `options.model` as overridden, recorded in the manifest and runs;
- usage: a run at 0.96 utilisation is recorded and stops the batch, 0.5 does not; a `rejected`
  event stops without recording and prints the resume hint; `apiKeySource` other than `none`
  stops;
- three infrastructure failures in a row stop with nothing recorded; resuming with another model
  is refused.

No real model runs were made by the tests; real runs are under Runs below.

## Runs (2026-12-29)

Sample `sample-s30` (seed 29): 16 laundering alerts, 2 per typology, and 8 non-laundering ones; K = 1.
List prices are the SDK's client-side estimate; the runs used the subscription.

| Run | Laundering escalated | Non-laundering low priority | Typology right | Citations all pass (L / C) | Fail-safe (citations) | $/case | s/case |
| - | - | - | - | - | - | - | - |
| `haiku-base` (all Haiku) | 16/16 | 0/8 | 18.8% | 69% / 88% | 6 | 0.046 | 193 |
| `sonnet-writer-verifier` | 16/16 | 0/8 | 18.8% | 56% / 62.5% | 10 | 0.301 | 127 |
| `haiku-v2` (checker fixes, typology `none`, writer rules) | 16/16 | 0/8 | 31.2% | 81% / 100% | 3 | 0.046 | 197 |
| `haiku-v3` (transaction analyst fetches the records behind each flow) | 16/16 | 0/8 | 31.2% | 75% / 75% | 6 | 0.047 | 206 |
| `holdout-s31` (v3 + fixes, fresh sample, seed 31) | 16/16 | 1/8 | 6.2% | 81% / 88% | 4 | 0.045 | 198 |

- **Model per role:** Haiku for every role stays the default. Sonnet for the writer and the
  verifier was better on no metric and cost 6.6x.
- **Non-laundering 0/8:** four non-laundering alerts have real LCTR duties on their own parties and one is in the
  top decile, so low priority is correctly blocked. The other three had no duty and a low
  percentile, but every agent named a typology for an ordinary shape. The typology prompt now
  says a shape alone is not a pattern.
- **Fail-safe escalations:** replaying the final drafts showed most were checker false
  positives (bank ids read as counts or amounts, "16 SAR transfers", duty totals beside their
  rule id, `;` list totals, the other accounts' duty count without a rule id). After the fixes
  the replay leaves 1 of 24 (Haiku) and 4 of 24 (Sonnet) failing, all real writer errors.
- **`haiku-v2`:** typology right 18.8% -> 31.2% and case pass (laundering) 12.5% -> 31.2%,
  with escalation unchanged at 16/16. Fail-safes fell from 6 to 3, all real writer errors (two
  totals over payments the sentence does not cite, one "no duty" when judgement items
  remained). Non-laundering stayed 0/8: four have LCTR duties on their own parties, one is at the 90th
  percentile and one has open verifier issues. In the other two (4800884 fan-in, 5057876
  gather-scatter; 72nd and 19th percentile, no duty) the specialist still named a typology
  for a short burst of payments (confidence 0.6 and 0.5) and the case lead escalated on that shape. Evidence recall moved within noise (cited
  41.6% -> 36.6%, retrieved 42.7% -> 47.6%).
- **`haiku-v3`:** evidence recall up about 7 points (cited 36.6% -> 43.5%, retrieved
  47.6% -> 54.7%; the intervals include 0) for 5% more time per case. Fail-safes rose to 6:
  replaying the final drafts, 2 were checker false positives ("no duty check was run" and
  "has no duty id" read as claims of no duty; fixed), 3 are real (a sum off by 1.00, an amount
  carried over from the sentence before, an account repeated from a wrong note) and 1 is a
  negated mention ("[tx:...] is not part of the 4,061.64 chain"), left as is. Round 1 had 15
  malformed citations, all `[tx:1, tx:2]` lists; these are now split before the check, so a
  revision is no longer spent on them.
- **`holdout-s31`** (24 alerts never used for tuning, s30 excluded): laundering escalated
  16/16 and the first non-laundering alert reached low priority (1/8). Typology right fell to 6.2%
  (1/16): the 18.8% -> 31.2% on s30 did not carry over, so treat it as fitted to s30 or noise.
  Naming the typology stays the weakest part; the recommendation does not depend on it for
  laundering alerts. Recall cited 31.9%, retrieved 45.1%.

## Integration (for the integration lead)

- **Nothing to wire in the workflow or service.** The runner uses `GraphEngine.start` and the
  public `Orchestrator` constructor only. No catalog entries or Cedar permits: no new tool.
- **Model per role.** Done: `build_engine` passes the dict through as
  `OrchestratorConfig.model_per_role`; the old `RoleModelQuery` SDK wrapper is gone.
- **A crashed run is redone from a fresh case.** Resuming its checkpoint instead
  (`GraphEngine.resume`) would save about 3 minutes per crash; not done, to keep one case per
  record.
- **Regression suite.** agents-meta-2026 suggests a 20–30 case regression suite built from the
  failures this check finds; `--exclude` keeps alerts used for tuning out of a fresh eval sample.
