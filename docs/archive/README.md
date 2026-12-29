# Archive: research and benchmark material

These files are not on the product path. They record the research that shaped Mailo v2: the
pre-registered headroom test that decided "ML triages, agents investigate", the memo-injection
benchmark plan, the prior-art checks and the early project plans. Nothing in the product reads
them, and the current design lives in `docs/architecture-v3.md` and the per-component docs in
`docs/`.

| File | What it is |
| - | - |
| [analysis-plan.md](analysis-plan.md) | Frozen pre-registered plan for the headroom test (agent vs XGBoost re-ranker on 200 detector alerts), with 2 amendments. Implemented by `src/aml_triage/analysis.py`. |
| [headroom-audit.md](headroom-audit.md) | Draft write-up of the headroom test result (KILL: agent AUROC 0.477 vs re-ranker 0.946). |
| [figures/](figures/) | ROC and FP-vs-TP figures for that write-up (`scripts/make_headroom_figures.py`). |
| [injection-plan.md](injection-plan.md) | Frozen pre-registered plan for the memo-injection benchmark (gateway vs raw arms). Implemented by `src/aml_triage/evals/injection/`. Not run yet. |
| [prior-art.md](prior-art.md), [scoop-check.md](scoop-check.md) | Literature and repo surveys from 2026-12-12 and 2026-12-13. |
| [early-failure-signs.md](early-failure-signs.md) | Stop/pivot checks drafted before the headroom test. |
| [elmi-notes.md](elmi-notes.md), [elmi.pdf](elmi.pdf) | Notes on and the PDF (CC BY 4.0) of ELMI (Fu, 2026), whose ledger, checker and verifier design the agents borrow. |
| [plan.md](plan.md) | The original "agent vs XGBoost" project plan (2026-12-13), written before the headroom test. |
| [assistant-plan.md](assistant-plan.md) | The v2 build plan for the investigation assistant (superseded by `docs/architecture-v3.md`). |

The two frozen plans are kept byte-for-byte as they were frozen. Paths inside these files are as
of writing: a mention of `docs/<name>.md` for any file above now means `docs/archive/<name>.md`.
The headroom report itself stays at `outputs/headroom_report.md`, where the analysis writes it.
