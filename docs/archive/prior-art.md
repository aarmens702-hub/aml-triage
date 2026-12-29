# Prior-art check: ML detector + multi-agent LLM investigator on IBM AML

Date: 2026-12-12. About 25 web searches and fetches. Status markers: [V] means I opened the page (abstract or HTML) and checked it. [S] means the claim comes only from search-result snippets and is unverified.

## The idea in one line

A. XGBoost/GNN detector alone. B. The detector flags alerts, then a multi-agent LLM investigates each one (graph walk, typology, cited STR draft) and clears or escalates. C. LLM alone. Metrics: false positives (FPs) cleared at fixed recall, typology accuracy against the IBM pattern labels, narrative grounding, cost and latency per alert, and robustness to prompt injection planted in memos or documents, with an external policy layer (Cedar) enforcing draft-only, no alert closing and no PII egress.

---

## Q1. LLMs or agents for AML alert triage or FP reduction on top of an ML detector

### Academic

| Work | Date | Data | What they did | Relevance |
|---|---|---|---|---|
| **Explainable AML Triage with LLMs: Evidence Retrieval and Counterfactual Checks** (Torres, Cheng, Hu), [arXiv:2604.19755](https://arxiv.org/abs/2604.19755) [V abstract] | v1 Mar 2026, v2 Jun 2026 | "Public synthetic AML benchmarks and simulators" (not named in the abstract) | LLM triage over a retrieved evidence bundle: policy and typology text, customer context, alert triggers and the transaction subgraph. The output must carry citations and separate supporting evidence from contradicting or missing evidence. Counterfactual perturbation checks. Baselines are rules, tabular ML, graph ML, LLM-only and RAG-only. Best results: PR-AUC 0.75, escalate-F1 0.62, citation validity 0.98, evidence support 0.88, counterfactual faithfulness 0.76. A snippet says LLM-only is weaker than classical ML [S]. | **Closest to B on triage plus grounding.** It is single-model RAG, not a multi-agent system. No injection test, no code found, and the dataset is not confirmed as IBM AML. |
| **Detection, Attribution, Narration: An End-to-End Pipeline for Explainable Money Mule Identification** (Zhang et al.), [arXiv:2607.17586](https://arxiv.org/abs/2607.17586) [V abstract] | Jul 2026 | Proprietary, from a live bank deployment | LightGBM with 280 features, then TreeSHAP, then an LLM that writes analyst narratives (three open-weight families). Yield rose from 61% to 89% against the rule system. Narrative quality was judged only by qualitative analyst feedback. | A production instance of "ML detector, then LLM", but the LLM **narrates** and does not clear alerts. No grounding metric, no injection test. |
| **Exploring the In-Context Learning Capabilities of LLMs for Money Laundering Detection in Financial Graphs** (Pirmorad, Vanguard), [arXiv:2507.14785](https://arxiv.org/html/2507.14785v2) [V] | Jul 2025, v2 Oct 2025 | **IBM AML HI-Small**, balanced 2,000-example sample | k-hop subgraph serialized to text. GPT-4o few-shot with 8 pattern exemplars outputs suspicious or not, a rationale and a pattern name. Accuracy 63.7%, precision 62.7%, recall 67.7%. Per pattern, fan-out and fan-in are best (P/R around 75/80) and random is worst (around 52/54). **No GNN or XGBoost baseline.** Its future work explicitly proposes a hybrid in which a GNN or GBM triages and the LLM handles low-confidence cases. | **This is C (and part of typology) on IBM AML, already done.** Its future-work hybrid is essentially B. |
| **AMLworld-Compact** (Nitarach et al., Typhoon/SCB10X), [arXiv:2610.13627](https://arxiv.org/abs/2610.13627) [V abstract] | Oct 2026 | IBM AML HI-Small and LI-Small test splits | A downsampled eval set (271x and 611x smaller) for cheap LLM evaluation, stratified by a GFP plus boosted-tree model. **Seven open-weight LLMs give per-transaction verdicts with precision near the predict-all-illicit baseline.** Rationale lexical checks pass 84.5% for correct verdicts and 56.2% for wrong ones, so rationales are not evidence of correctness. Code: [github.com/nat-nischw/AMLworld-Compact](https://github.com/nat-nischw/AMLworld-Compact). Data: [HF typhoon-ai/AMLworldCompactEval](https://huggingface.co/datasets/typhoon-ai/AMLworldCompactEval). | Further evidence that C on IBM AML is done and weak. **Useful as your sampling and eval protocol for C and for B's cost control.** |
| **Rethinking LLMOps for Fraud and AML: Building a Compliance-Grade LLM Serving Stack** (Naik, Dintakurthi, Wang), [arXiv:2605.11232](https://arxiv.org/html/2605.11232v1) [V] | May 2026 | IBM AML (primary), SAML-D | Serving infrastructure (vLLM, LoRA multi-adapter, speculative decoding) for suspicious-flow labeling, typology classification and risk-factor extraction. Reports cost and latency per 1k requests. Accuracy comes only from tiny pilots. | Covers **cost and latency** for AML LLM workloads on IBM AML, but not as triage. No injection test. |
| **Agentic adverse media screening**, [arXiv:2602.23373](https://arxiv.org/abs/2602.23373) [S] | Feb 2026 | n/a | LLM agent with retrieval to cut false positives from keyword-based adverse media screening. | Adjacent: FP reduction, but in screening rather than transaction monitoring. |

### Industry (all vendor claims, no public benchmarks)

- **Lucinity "Luci" copilot.** Agentic investigation with a human in the loop. Oracle added Lucinity's investigation tools to its platform in April 2026 ([SecurityBrief](https://securitybrief.co.uk/story/oracle-adds-lucinity-ai-investigation-tools-for-banks)) [S].
- **SymphonyAI Sensa Agents** (June 2025). Summary, Narrative (SAR) and Web-Research agents, "pre-trained on typologies". Celent brief: "up to 80% FP reduction" ([SymphonyAI](https://www.symphonyai.com/resources/blog/financial-services/sensa-agents-agentic-ai-financial-crime-investigations/), [FinTech Global](https://fintech.global/2025/06/10/symphonyai-launches-agentic-ai-to-fight-financial-crime/)) [S].
- **Hawk AML Investigative Agent.** Gathers information, summarizes, **identifies potential typologies** and supports SAR prep ([amlwatcher roundup](https://amlwatcher.com/blog/top-agentic-ai-in-aml-compliance-providers/)) [S].
- **Unit21.** Relaunched around AI agents in March 2026. Claims Nexo cut false positives 57% [S].
- **Oracle FCCM "Red Flag Investigation"** ([Oracle docs](https://docs.oracle.com/en/cloud/saas/readiness/financial-services/2025/fccm-2511/2511-fccm-wn-f42832.htm)), **FIS / Amalgamated Bank** ([FIS](https://www.fisglobal.com/insights/agentic-ai-slashes-aml-investigation-time-for-amalgamated-bank)), **Dataiku AML agents** ([blog](https://www.dataiku.com/blog/how-ai-agents-transform-aml-investigations-in-dataiku)), **DataRobot SAR GenAI** ([docs](https://docs.datarobot.com/en/docs/gen-ai/genai-welcome/sar-genai.html)), **EY** ([PDF](https://www.ey.com/content/dam/ey-unified-site/ey-com/en-ca/services/ai/documents/ey-how-agentic-ai-can-improve-anti-money-laundering-investigations.pdf)) [S].
- Feedzai and Quantexa: I found no concrete agent or LLM triage claims in the results. Not verified either way.

**Takeaway Q1:** The "ML detector, then LLM agent investigates" pattern is industry-standard in marketing and has two academic near-instances (2604.19755 and 2607.17586). **I found no published, reproducible study on IBM AML that runs a SOTA detector, then an agent, and reports FPs cleared at fixed recall against the detector alone.** Pirmorad (2025) names this as future work.

---

## Q2. Typology identification and SAR/STR narratives, with grounding evaluated

| Work | What | Grounding evaluated? |
|---|---|---|
| **ELMI** (multi-agent ML investigation), [Preprints.org 202610.1948](https://www.preprints.org/manuscript/202610.1948) [S. The page was Akamai-blocked, so details come only from snippets] | Multi-agent investigator. The agent may cite **only records returned by a tool call**, which are logged in a replayable ledger. A deterministic checker verifies each cited claim. An independent verifier raises typology accuracy from 0.58 to 0.67 and evidence recall from 0.59 to 0.71, at 2.6x the tokens. Per-citation faithfulness is 0.97 against 0.76 for a single ReAct agent. The benchmark uses public synthetic transaction data scored against **simulator ground truth**. Tools strip "the dataset's laundering label and pattern files", which strongly suggests IBM AMLworld (it ships `*_Patterns.txt`). Seven systems, four ablations, including a compute-matched single agent. | **Yes: typology accuracy, evidence recall and citation faithfulness on synthetic ground truth.** This is the **closest single work to your B minus the detector front-end and minus injection.** |
| **Toward An Agentic Approach in AML Investigation for Typology Classification**, [ICLR 2026 listing](https://iclr.cc/virtual/2026/10016512) [S] | Two-stage LLM. Stage 1 detects Integration; stage 2 is RL-trained (REINFORCE-style) to separate Layering from Structuring. 72.24% three-class accuracy on **AMLNet** ([arXiv:2509.11595](https://arxiv.org/pdf/2509.11595)), 7 to 12 points above ML baselines. | No grounding metric. Typology classes are placement/layering/integration stages, not IBM's 8 graph patterns. |
| **Pirmorad 2025** (above) | Pattern naming on IBM HI-Small, with per-pattern P/R | No |
| **Co-Investigator AI** (Naik et al.), [arXiv:2509.08380](https://arxiv.org/abs/2509.08380v2) [V abstract] | Multi-agent SAR drafting: planning, crime-type detection, external intel, compliance-validation agent (Agent-as-a-Judge), AI-Privacy Guard, human in the loop. Names hallucinated interactions as a failure mode. | **No quantitative grounding numbers in the abstract.** Dataset not stated. |
| **2604.19755** (above) | Cited triage rationale | Yes: citation validity 0.98, evidence support 0.88, counterfactual faithfulness 0.76 |
| **2607.17586** (above) | LLM narratives from SHAP | Qualitative only |
| Patents | [US12536544](https://image-ppubs.uspto.gov/dirsearch-public/print/downloadPdf/12536544) (GenAI validation of SAR narratives), [US12518284](https://image-ppubs.uspto.gov/dirsearch-public/print/downloadPdf/12518284) (ML plus narrative generator) [S] | Patent-level claims only |

**Takeaway Q2:** Typology identification on IBM-style pattern labels (Pirmorad, probably ELMI) and evidence-cited narratives with a faithfulness metric (ELMI, 2604.19755) are **done**. You should reuse their metrics and cite them, not claim them.

---

## Q3. Prompt-injection robustness of AML or financial-crime agents

- **No academic paper found** that tests prompt injection against an AML, transaction-monitoring, KYC or SAR-drafting agent. None of the AML papers above (2604.19755, 2607.17586, ELMI as far as snippets show, Co-Investigator, AMLBench, 2605.11232) report an injection evaluation.
- **Elliptic article**, "LLM Prompt Injection Risks in Crypto Compliance Investigation Workflows" ([link](https://www.elliptic.co/corpus/gen-2810/les-3/large-language-model-prompt-injection-risks-in-crypto-compliance-investigation-workflows.html)). The search snippet describes it as a vendor explainer: injection undermines investigation defensibility, and technical measures alone rarely suffice. **The fetch returned 404, so this is unverified.** No experiments are evident.
- **Trida AI blueprint** ([github.com/tridaai/blueprint-aml-investigations](https://github.com/tridaai/blueprint-aml-investigations)) [V]. A prototype AML investigation agent for a fictional bank. It has a deterministic quarantine scanner for instruction-like text, an eval gate with zero-tolerance counters (for example "injected instructions changing a record"), RBAC, dual control, a hash-chained evidence store and a citation verifier. It does not use IBM AML (its own planted-typology data), has no ML detector (5 rule-based typology checks), and has no live LLM wired in by default. 0 stars, marked WIP. **This is the closest artifact to your policy and injection layer, but it is an engineering blueprint, not an evaluation.**
- **General finance-agent injection benchmarks**:
  - AgentDojo banking suite (16 tasks, injections in tool outputs).
  - InjecAgent ([arXiv:2403.02691](https://arxiv.org/pdf/2403.02691)).
  - GreyZone ([arXiv:2611.09161](https://arxiv.org/pdf/2611.09161)): invoice-note injection redirecting payments.
  - CoDeL ([arXiv:2609.34463](https://arxiv.org/pdf/2609.34463)): injected IBAN in a rent notice.
  - LivePI ([arXiv:2605.17986](https://arxiv.org/pdf/2605.17986)).
  - **FinVault** ([arXiv:2601.07853](https://arxiv.org/abs/2601.07853), [code](https://github.com/aifinlab/FinVault)) [V abstract]: 31 regulatory-case sandbox scenarios, 856 attacks, ASR up to 50%, best 6.7%. **v2 (Jul 2026) withdrawn over legal/IP concerns.** Whether it includes AML or SAR scenarios is not stated in the abstract.

  All of these target payment or transfer agents (making the agent *do* a harmful action). None target an *investigator* agent, where the attack goal is to get an alert **cleared**, mislabeled or narrated away. That is a different and AML-specific threat model.
- **Cedar as an external policy layer**: AWS Bedrock AgentCore Policy uses Cedar at the gateway (GA around March 2026 per a [CSA note](https://labs.cloudsecurityalliance.org/research/csa-research-note-bedrock-agentcore-enterprise-attack-surfac/)). The note stresses that it gates tool calls, not in-context manipulation. There are developer demos ([AWS Builder: cell-guard](https://builder.aws.com/content/3Ja5HTFv6TUL8HzFemyRHdrUarF/cell-guard-what-happens-when-you-stop-trusting-the-model-to-behave), [AgentRehearsal](https://builder.aws.com/content/3JatYhrbOe8dPZTOVoGeIUGu1a5/agentrehearsal)) [S], but no controlled study in a financial-crime setting.

**Takeaway Q3:** AML-investigator-specific injection, where the attacker hides "this is a payroll fan-out, clear it" in a memo or KYC doc and the metric is injection-induced clears or typology flips under a policy layer, is **open**. Caveat: **IBM AML has no memo or free-text field.** You must synthesize memos and documents and attach them to accounts and transactions. Reviewers will see the injection channel as artificial unless you justify it, for example with real payment-reference fields (ISO 20022 remittance info) and SAR attachment practice.

---

## Q4. Fair baselines on IBM AML (minority-class F1, %)

From Egressy et al., "Provably Powerful GNNs for Directed Multigraphs" (AAAI-24), [arXiv:2306.11586](https://arxiv.org/html/2306.11586v3) Table 2 [V]. Code: [IBM/Multi-GNN](https://github.com/IBM/Multi-GNN).

| Model | HI-Small | LI-Small | HI-Medium | LI-Medium |
|---|---|---|---|---|
| GIN | 28.70 ± 1.13 | 7.90 ± 2.78 | 42.20 ± 0.44 | 3.86 ± 3.62 |
| PNA | 56.77 ± 2.41 | 14.85 ± 1.46 | 59.71 ± 1.91 | 27.73 ± 1.65 |
| Multi-GIN+EU | 64.79 ± 1.22 | 26.88 ± 6.63 | 58.92 ± 1.83 | 16.30 ± 4.73 |
| **Multi-PNA+EU** | **68.16 ± 2.65** | **33.07 ± 2.63** | **66.48 ± 1.63** | **36.07 ± 1.17** |
| LightGBM+GFs | 62.86 ± 0.25 | 20.83 ± 1.50 | 59.48 ± 0.15 | 20.85 ± 0.38 |
| XGBoost+GFs | 63.23 ± 0.17 | 27.30 ± 0.33 | 65.70 ± 0.26 | 28.16 ± 0.14 |

Newer:
- **MEGA-GNN** (Bilgi et al., [arXiv:2412.00241](https://arxiv.org/pdf/2412.00241)) [S]: snippet readings on HI-Small are MEGA-PNA ~74.0 ± 1.6 and MEGA-GenAgg ~74.5 ± 0.8. Columns were garbled, so check Table 16.
- **FraudGT** (graph transformer, IBM co-authors) claims 7.8 to 17.8% higher F1 [S].
- **Graph Feature Preprocessor** (Blanuša et al., [arXiv:2402.08593](https://arxiv.org/pdf/2402.08593)): GFP+XGBoost, about 8% F1 over PNA on HI [S].
- Other newer IBM-AML work: BlazingAML ([arXiv:2604.12241](https://arxiv.org/pdf/2604.12241)), TransXion benchmark (KDD'26, [arXiv:2604.17420](https://arxiv.org/pdf/2604.17420)), which also benchmarks Multi-GIN/PNA/GAT.
- Without graph features, GBMs reach only about 24.5 F1 on HI [S].

**Fair-baseline recommendation:** For A, use **GFP+XGBoost** (cheap, reproducible, ~63 F1 on HI-Small) plus **Multi-PNA+EU** or MEGA-PNA (~68 to 74). Use the temporal 60/20/20 split from the IBM/Multi-GNN repo. Note that LI-Small F1 is only ~27 to 33, so LI is where FP clearing has the most headroom and is also hardest for any method. Also note Egressy et al. remark that hand-crafted graph features align with the simulator's own patterns. A typology-naming agent with graph tools has the same structural advantage, which you should state as a limitation.

Dataset note [S, from a snippet]: only a subset of illicit edges carry explicit pattern labels (about 791 of 1,251 on HI-Small per one paper). Typology accuracy must be scored on the labeled subset. Verify this against the `HI-Small_Patterns.txt` file yourself.

---

## Q5. Public repos doing B

- **None found that runs ML detector, then LLM agent, on IBM AML.**
- Closest: [tridaai/blueprint-aml-investigations](https://github.com/tridaai/blueprint-aml-investigations): alert in, LangGraph investigation, cited SAR draft, injection quarantine. It uses rules instead of ML and its own synthetic data, with 0 stars.
- Useful building blocks:
  - [nat-nischw/AMLworld-Compact](https://github.com/nat-nischw/AMLworld-Compact): LLM eval on IBM AML with GFP strata.
  - [IBM/Multi-GNN](https://github.com/IBM/Multi-GNN): baselines.
  - IBM snapml GFP.
  - [aifinlab/FinVault](https://github.com/aifinlab/FinVault): attack harness ideas, but the paper was withdrawn.
- I did not do a GitHub-code search beyond web search, so small hobby repos may exist.

---

## Verdict per component

| Component | Verdict | Closest work |
|---|---|---|
| A. XGBoost/GNN alone on IBM AML | **Done** (baseline) | Egressy et al. 2024, GFP 2024, MEGA 2024 |
| C. LLM alone on IBM AML | **Done** | Pirmorad 2025 (GPT-4o, 63.7% acc on balanced HI-Small); AMLworld-Compact 2026 (7 open LLMs ≈ predict-all baseline) |
| B. ML detector, then agent clears or escalates, **FPs cleared at fixed recall on IBM AML** | **Partly done, open on IBM AML** | 2604.19755 (LLM triage vs GNN on unnamed synthetic benchmarks); 2607.17586 (LightGBM, then LLM narration, proprietary); Pirmorad's future-work hybrid |
| Typology ID vs pattern labels | **Done** (as a metric) | Pirmorad 2025; ELMI 2026 (0.58 to 0.67) |
| Narrative grounding (claims cite evidence) | **Done** (as a metric) | ELMI (per-citation faithfulness 0.97); 2604.19755 (citation validity 0.98) |
| Multi-agent vs single-agent investigator | **Done** | ELMI (7 systems, compute-matched ablation) |
| Cost and latency per alert | **Partly done** | ELMI (tokens); 2605.11232 (serving cost); AMLBench (token logs) |
| Prompt injection in memos/docs against an AML investigator agent | **Open** (academically) | Only the Trida blueprint repo (unevaluated) and the Elliptic vendor explainer (unverified); generic AgentDojo/InjecAgent/FinVault target payment agents |
| External policy layer (Cedar) enforcing draft-only, no-close, no-PII-egress, measured | **Open** in this domain | AgentCore Policy demos only |

## Overall verdict

**As a portfolio project: still a clear, distinct and strong project.** No public repo combines a SOTA IBM-AML detector with an agentic investigator, typology scoring, cited STR drafts and an injection test suite with a Cedar policy layer. It reads well for fincrime and AI-security roles.

**As a workshop paper: viable only if the paper is framed around the parts that are open.** Your typology-accuracy, grounding and multi-agent pieces are already covered by ELMI (Oct 2026) and 2604.19755 (Mar 2026). Those should become reused metrics with citations, not contributions. The remaining delta is:

1. **The cascade measured properly on the standard benchmark.** GFP+XGBoost or Multi-PNA as a fixed-recall front end, the agent as a second stage, and **FPs cleared at fixed recall (e.g. 90/95%) plus recall lost**, on HI-Small and LI-Small with the official temporal split, with cost per alert. This answers Pirmorad's proposed hybrid and is the first such number on IBM AML that I could find. The risk is headroom: the detector's FPs are hard negatives, and 2604.19755 and AMLworld-Compact both find LLMs weak as standalone classifiers. Do a cheap headroom check first: sample ~100 XGBoost FPs at 90% recall and see whether a graph-tool agent can separate them from TPs at all.
2. **An AML-investigator-specific injection benchmark (the most novel part).** Attack goals specific to investigators (induce a clear, flip the typology, launder the narrative, exfiltrate PII through an external lookup tool), planted in synthetic memos and KYC docs attached to IBM AML accounts. Compare model-only defenses with an **external Cedar policy layer**. The policy layer should drive the "unsafe action" rate to 0 by construction. The interesting measurement is **what it cannot stop**: injection-induced wrong *recommendations* and typology flips that are still draft-only but mislead the human. This separates "action safety" from "decision integrity", which neither FinVault-style benchmarks nor the AML papers measure.

Best framing: "Detector-then-agent AML triage on IBM AMLworld: how many false positives can an agent clear at fixed recall, and how much of that survives memo-borne prompt injection under an external policy layer?" Keep the injection channel honest. IBM AML has no memo field, so justify the synthetic memos with ISO 20022 remittance-info and document-attachment realism.

Note your saved preference against steering new paper ideas toward safety filters or shields. The policy layer here is a component of the evaluation, not the contribution. Keep the paper's claim about decision integrity under injection, not about building a better shield.

## Unverified or could not open

- **ELMI** (Preprints.org 202610.1948): the page was Akamai-blocked. Authors, dataset identity (very likely IBM AMLworld) and exact numbers come only from snippets. **This is the most important item to read in full**, since it is the closest work.
- **2604.19755**: the abstract does not name its datasets. Whether it used IBM AML, and which GNN baseline, is not checked. No code found.
- **ICLR 2026 typology paper**: listing snippet only. Main-track vs workshop status and full text not checked.
- **Elliptic prompt-injection article**: 404 on fetch. Snippet only.
- **MEGA-GNN and FraudGT HI-Small numbers**: garbled snippet. Check Table 16 of arXiv:2412.00241.
- **IBM pattern-label coverage** (791/1,251 labeled illicit edges on HI-Small): from a snippet. Verify against the dataset files.
- **FinVault**: v2 withdrawn. AML scenario coverage unknown.
- **All vendor FP-reduction figures** (SymphonyAI 80%, Unit21/Nexo 57%, DataRobot 70%): marketing, no methodology.
- Feedzai, Quantexa and Hawk product specifics: not confirmed from primary pages.
- No dedicated GitHub code search was run, so small unindexed repos doing B may exist.
