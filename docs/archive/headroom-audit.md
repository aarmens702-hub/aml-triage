> **DRAFT for Aarmen to rewrite.** Working draft, not final prose. Every number is copied from the
> repo files named next to it; the items still to check are listed at the end. Written 2026-12-13.

# Can an LLM agent clear a detector's false positives? A pre-registered headroom test on IBM AML

## Abstract

Banks run a machine-learning detector over transactions and send every alert above a threshold to
a human. Vendors now sell LLM agents that investigate these alerts and clear the false ones. We
tested that claim on the IBM AML HI-Small dataset with a plan frozen before any data was seen. Our
XGBoost detector flagged test transactions at 90% validation recall, and a single Claude Haiku
agent with four past-only, label-free tools investigated 100 true-positive and 100
false-positive alerts. Allowed to lose at most 2 true positives, the agent cleared 5% of the false
positives. A second XGBoost trained on validation alerts cleared 25%. The agent's area under the ROC curve (AUROC) was 0.477,
against 0.946 for the second XGBoost. Both pre-registered kill rules fired. The agent's scores did
not separate true positives from the detector's false positives, so in our follow-up system ML
does the triage and agents only gather evidence for a human.

## 1. Question

An anti-money-laundering (AML) detector is tuned for high recall, so most of its alerts are false
positives (FPs). In our test set 95% of alerts are FPs, as Section 2 shows. Each one costs an
analyst's time. The question is whether an LLM agent placed after the detector can **clear** FPs, meaning
close them without human review, while losing almost none of the true positives (TPs).

Three things make the question worth a controlled test.

- **Vendor claims.** SymphonyAI cites "up to 80%" FP reduction for its Sensa agents, and Unit21
  reports a 57% cut at Nexo. None of these figures come with a method or a public benchmark.
- **Easy negatives in the closest paper.** ELMI (Fu, 2026) reports 0.88 verdict accuracy for a
  tool-using investigator on the same dataset. Its benign cases are random clean accounts, and no
  detector sits in front. A bank's hard negatives are the detector's own FPs, and ELMI does not
  test those.
- **A public warning sign.** An open repository (sehaj-deep/aml-investigation-agent, Oct 2026)
  puts an XGBoost detector and a LangGraph agent on HI-Small. On 150 alerts its README reports
  that the agent recommends closing 33% of the true laundering alerts. There is no fixed-recall accounting and no
  non-LLM baseline.

We wrote the analysis plan (`docs/analysis-plan.md`) before downloading the data. It fixes the
sample, the metric, a cheap non-LLM baseline and the kill rules. Two amendments were added and
approved before the sample was drawn and before any agent ran on real data. This report covers
only the pre-specified analyses.

## 2. Setup

**Data and split.** IBM AML HI-Small has 5,078,345 synthetic transactions, of which 5,177 are
laundering. We used the temporal split rule from IBM's Multi-GNN code (Egressy et al., 2024).

| Split | Days | Transactions | Laundering |
|---|---|---|---|
| Train | 0–5 | 3,248,921 | 2,530 |
| Validation | 6–7 | 965,524 | 1,036 |
| Test | 8–17 | 863,900 | 1,611 |

**Detector.** Egressy et al. report minority-class F1 of 63.23 for XGBoost with IBM's Graph
Feature Preprocessor. That preprocessor (Snap ML) has no macOS arm64 build. We therefore built our
own 61 graph features in DuckDB. Each feature uses only transactions strictly earlier than the
edge it describes. They cover fan-in and fan-out, windowed counts and sums, reverse edges and
3-cycles. Our detector reaches test minority F1 **59.83**, 3.4 points below the published baseline. Its
test PR-AUC is 0.613 and its ROC-AUC 0.981. We did not tune it further.

**Alerts.** The alert threshold is set on validation for 90% recall (0.0167). On test this gives
31,034 alerts, of which 1,457 are TPs. Test precision is 4.7% and test recall 90.4%.

**Sample (Amendment 1).** From Sep 11 onward the test data is a sparse tail that is almost all
laundering. It holds 647 TP and 84 FP alerts, and we treat it as a simulator artifact. The sample therefore
comes only from alerts before 2022-09-11 00:00. That pool holds 810 TPs and 29,493 FPs. With seed
13 we drew 100 FPs and 100 TPs uniformly, and a 50-alert subset (25 of each) for the stability and
leakage checks. The sample file stores ids only, never labels.

**Agent.** One Claude Haiku agent, model `claude-haiku-5-5` with default thinking, ran through
Claude Code in headless mode (`claude -p`) on a Claude subscription. Each run started in an empty folder with
our own system prompt, no memory, no built-in tools and at most 15 turns. The agent had four
read-only tools modelled on ELMI. They return an account summary, a list of transactions, the
counterparties of an account, and one transaction by id. Each call returns at most 50 records and
a truncation flag. The tools serve only transactions at or before the alert's timestamp, and this
cut is enforced in the tool server. No label, typology or detector score is visible to the agent.
The agent returns a decision (clear or escalate), a probability of laundering, a typology, cited
evidence ids and a rationale.

While building the tools we found a label leak in the raw row order. In HI-Small the laundering
rows sit out of place in the CSV. Within a minute their mean row-order rank is 0.27 against 0.50
for normal rows, and the mean row gap to the next transaction in time is 142k rows against 694.
The raw row index and the numeric account ids follow this order, so the agent sees neither. It
gets an opaque transaction id ranked by timestamp and content, and accounts as `<bank>:<account>`
strings.

**Re-ranker (Amendment 2).** The non-LLM baseline is a second XGBoost trained only on the 56,383
validation alerts, 933 of them laundering. Its features describe the sender and receiver over 1, 3, 7 and
14 days, plus 2-hop reach and cycle flags, and they also include the detector's score. Including
the score makes this the strictest baseline. Depth 4 and learning rate 0.05 were fixed in advance,
and 5-fold cross-validation on validation chose 122 rounds. The re-ranker
sees transactions at or before the alert's minute, the same cut as the agent.

*Disclosure.* While testing code, before Amendment 2 was frozen, the AI coding agent writing the analysis code computed test
metrics on a throwaway sample drawn from the same pool with seed 999. There the re-ranker cleared
about 45% of FPs at AUROC 0.94. The detector score alone cleared about 16% at AUROC 0.90. The
choice to include the detector score was frozen after this peek. No decision rule changed.

**Metric and rules.** The primary metric is *FP cleared at ≤ 2% TP lost*. We sweep a threshold
on each method's score and take the largest one that clears at most 2 of the 100 TPs. The metric
is the share of the 100 FPs cleared at that threshold. We also report AUROC (TP vs FP). Both get
95% bootstrap CIs from 2,000 resamples drawn within class. The agent's score is its probability of
laundering from run 0. A failed run would count as escalate, but none failed. The plan kills the
agent-triage idea if the agent clears under 15% of FPs, or if the re-ranker comes within 5 points of the agent
or beats it. It also flags leakage if past-only and all-data runs on the subset differ by more
than 50% relative, and instability if decisions flip on more than 15% of the subset across three
runs.

## 3. Results

All 350 agent runs returned valid output (200 main runs, 50 all-data runs and 100 repeats). Source
for this section is `outputs/headroom_report.json` and `outputs/headroom_report.md`.

| Method | FP cleared at ≤ 2 TPs lost (95% CI) | TPs cleared | AUROC (95% CI) |
|---|---|---|---|
| Agent (Haiku) | 5.0% [0.0%, 18.0%] | 1 | 0.477 [0.396, 0.559] |
| Re-ranker | 25.0% [5.0%, 85.0%] | 2 | 0.946 [0.910, 0.977] |

**Kill rules.** The agent cleared 5.0% of FPs, below the 15% bar. The re-ranker cleared 25.0%,
which is above the agent's 5.0% minus 5 points. Both kill rules fired, so the verdict is KILL.

**Ranking.** Figure 1 shows the agent's probability of laundering ranking TPs above FPs about as
often as a coin. Its AUROC is 0.477 with CI 0.396–0.559. The re-ranker's CI of 0.910–0.977 lies
well above it.

**The agent's own decisions.** Its clear-or-escalate output is a single operating point, which the
rules do not use. It cleared 16 of the 100 FPs and 10 of the 100 TPs. That is five times the 2-TP
limit (Figure 2).

**Leakage check.** On the 50-alert subset, past-only and all-data runs both cleared 0 of 25 FPs at
zero TPs lost. The relative difference is 0%, so the flag did not fire. With zero clears in both
modes, though, this check had little power to detect a leak.

**Stability.** Across three past-only runs on the same 50 alerts, 7 alerts changed decision
and 43 were stable. The flip rate of 14.0% sits just under the 15% flag.

![ROC curves of the agent and the re-ranker](figures/headroom_roc.png)

*Figure 1. ROC curves of the two frozen scores on the 200-alert sample. A visualisation of the
pre-specified AUROC metric; CIs are from the frozen report.*

![FP cleared against TP cleared](figures/headroom_fp_vs_tp.png)

*Figure 2. Share of FPs cleared against share of TPs cleared as the clearing threshold moves. A
visualisation of the pre-specified primary metric. Dots mark the frozen values at the 2-TP limit
with their bootstrap CIs; the diamond is the agent's binary decision. The x-axis stops at 20%.*

## 4. What the result supports

On this sample, the agent's laundering probability does not separate the detector's FPs from its
TPs. Its AUROC CI includes 0.5. A cheap model that sees the same past window and the detector's
score separates them well. The agent's binary decisions would clear one TP in ten.

The result does not show how much a re-ranker can clear in general. Its CI on the primary metric
runs from 5% to 85%, because with 100 TPs the threshold rests on the third-lowest TP score.

## 5. Limitations

- **One model, one agent.** Only Claude Haiku, in a single-agent setup with 15 turns and four
  tools. Larger models, more turns or a multi-agent design could behave differently. The plan
  treats other models as exploratory, and we ran none.
- **Synthetic data, possible contamination.** HI-Small comes from a simulator, and its tail shows
  artifacts (Amendment 1). The dataset has been public since 2023, so a model may have seen it, as
  ELMI also notes. The row-order leak shows how easily such data leaks labels.
- **Small sample.** 100 TPs make "≤ 2% lost" a 2-case threshold, so both CIs on the primary metric
  are wide. The plan calls this test a go/no-go screen and names a 500–1,000-alert evaluation as
  the result. That evaluation was not run because the screen killed the idea.
- **Detector below the published baseline.** Our features replace IBM's preprocessor, and the F1
  is 59.83 against 63.23.
- **Weak leakage check.** It compared two runs that each cleared zero FPs.
- **The peek.** The re-ranker design (detector score included) was frozen after a throwaway-sample
  look at test metrics. The agent was not run on that sample.

## 6. What this means for system design

The test killed "the agent decides which alerts to clear". It did not test whether an agent
helps a human investigate. Our follow-up system (`docs/assistant-plan.md`) follows the measurement.
The detector and the re-ranker score and rank the alerts. Agents gather evidence, follow the money,
name the pattern and draft a cited case for a human. No agent clears or files anything. This split
also narrows the attack surface, since text planted in a transaction memo cannot clear an alert.

## 7. Related work

**Detectors on IBM AML.** Egressy et al. (2024) provide the temporal split we use and report XGBoost
with graph features at 63.23 F1 on HI-Small and Multi-PNA+EU at 68.16. Blanuša et al. (2024)
describe the Graph Feature Preprocessor behind the XGBoost result.

**LLMs alone on IBM AML.** Pirmorad (2025) prompts GPT-4o with serialized subgraphs from a balanced
HI-Small sample and reaches 63.7% accuracy. Its future work proposes the hybrid we test, where a
graph model triages and an LLM handles hard cases. AMLworld-Compact (Nitarach et al., 2026) finds
seven open-weight LLMs near the predict-all-illicit baseline on HI-Small and LI-Small.

**LLM triage and investigation.** Torres et al. (2026) use retrieval-grounded LLM triage on
SynthAML10, AMLSim and Elliptic and report higher PR-AUC than GBDT and GNN baselines. They define a
fixed-recall workload measure but report no value for it, and the LLM replaces the detector. ELMI
(Fu, 2026) evaluates an evidence-ledger multi-agent investigator on HI-Small against clean benign
accounts at a 2:1 laundering prior. Zhang et al. (2026) place an LLM after a LightGBM detector at a
bank, but the LLM only writes narratives. We reuse ELMI's tool design and its contamination
caveat.

**Non-LLM re-ranking.** Feedzai (arXiv 2112.07508) reports about 80% FP reduction at over 90% TP
recall with graph ML after rules, on real bank data. This is the precedent for our re-ranker
baseline.

**Informal and commercial.** The sehaj-deep repository (2026) is the nearest public build of our
setup. Vendors (SymphonyAI, Unit21, Lucinity, Hawk, FIS) sell investigator agents with no public
benchmark.

## References (from docs/prior-art.md, docs/scoop-check.md, docs/elmi-notes.md)

- Blanuša et al. Graph Feature Preprocessor. arXiv 2402.08593, 2024.
- Egressy et al. Provably Powerful Graph Neural Networks for Directed Multigraphs. AAAI-24.
  arXiv 2306.11586. Code: github.com/IBM/Multi-GNN.
- Feedzai. AML alert optimization with graph ML. arXiv 2112.07508, 2021.
- Fu, K. Evidence-Ledger Multi-Agent Investigation for Traceable Anti-Money-Laundering Reporting
  (ELMI). Preprints.org 202610.1948, Oct 2026. DOI 10.20944/preprints202610.1948.v1.
- Nitarach et al. AMLworld-Compact. arXiv 2610.13627, Oct 2026.
- Pirmorad. Exploring the In-Context Learning Capabilities of LLMs for Money Laundering Detection
  in Financial Graphs. arXiv 2507.14785, 2025.
- Torres, Cheng and Hu. Explainable AML Triage with LLMs: Evidence Retrieval and Counterfactual
  Checks. arXiv 2604.19755, 2026.
- Zhang et al. Detection, Attribution, Narration: An End-to-End Pipeline for Explainable Money
  Mule Identification. arXiv 2607.17586, 2026.
- sehaj-deep/aml-investigation-agent. GitHub, Oct 2026 (README numbers, not audited).
- SymphonyAI Sensa Agents and Unit21/Nexo claims: vendor pages listed in docs/prior-art.md.
- Dataset: IBM Transactions for Anti-Money-Laundering, Kaggle
  `ealtman2019/ibm-transactions-for-anti-money-laundering-aml`, version 8.

## Notes for Aarmen (delete before submission)

- The dataset paper (Altman et al., NeurIPS 2023 Datasets and Benchmarks) is not cited anywhere
  in the repo docs. Check it before citing.
- `docs/prior-art.md` marks the Feedzai paper, the vendor figures and the MEGA/FraudGT numbers as
  snippet-only. Open them before citing.
- `docs/scoop-check.md` gives ELMI typology accuracy as 0.58 → 0.67 (from the abstract), while
  `docs/elmi-notes.md` (full PDF) gives ReAct 0.56 and ELMI 0.67. This draft avoids the number.
- Account count is 515,088 in `README.md` and 515,080 in `docs/elmi-notes.md` (ELMI's figure).
  This draft avoids it.
- The `src/aml_triage/reranker.py` docstring still says the default history cut is strict
  (ts < t). The main run used `strict_past: false` (ts ≤ t), matching Amendment 2
  (`outputs/reranker/info.json`).
- The plan says the no-score re-ranker is "reported as exploratory", but its test numbers are not
  in the report files, so it is left out here.
- Figures: `scripts/make_headroom_figures.py` (run with
  `nice -n 10 ~/.local/bin/uv run --with matplotlib python scripts/make_headroom_figures.py`).
