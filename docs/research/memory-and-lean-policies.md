# Research brief: agent memory, and Lean for real AML rules

Written 2026-12-28. Every claim carries the date of its source. Items marked **(unverified)** come
from memory or a secondary source and were not re-checked against a primary source today. The
Justice Laws site (laws-lois.justice.gc.ca) blocked automated reads, so statute wording below comes
from FINTRAC's guidance pages or from search snippets of the statute. Check it in a browser before
quoting it anywhere public.

Grounding read for this brief: `docs/core-memory.md`, `docs/lean-proofs.md`, `docs/core-gateway.md`,
`policies/*.cedar`, `README.md`, `docs/data-schema.md`.

---

## Part A: agent memory, late 2026

### A1. The taxonomy and how systems implement it

Most systems still use the cognitive-science split. **Working memory** is what sits in the context
window. **Episodic memory** records what happened in past sessions. **Semantic memory** holds facts,
whether about the user, entities or the world. **Procedural memory** holds how to do things, as
rules, playbooks or prompt edits. Surveys such as Hu et al. ([arXiv 2512.13564](https://arxiv.org/abs/2512.13564), Dec 2025)
regroup the same parts. Du et al. ([arXiv 2505.00675](https://arxiv.org/abs/2505.00675), May 2025)
list six operations (consolidation, updating, indexing, forgetting, retrieval, compression), which
make a useful design checklist.

| System | What it does (date of source) |
| - | - |
| **AgentCore Memory** | Short-term events plus long-term records extracted by *strategies*. The built-in set is SEMANTIC, SUMMARIZATION, USER_PREFERENCE and EPISODIC ([harness memory doc](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-memory.html), read 2026-12-28). Episodic was announced at re:Invent 2025. It writes a record only once it detects a *completed episode*, and a *reflection* step finds patterns across episodes ([episodic strategy doc](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/episodic-memory-strategy.html)). The docs warn that reflections can span actors in one memory resource. There are three tiers: built-in, built-in with overrides (your prompts and model) and self-managed (your pipeline) ([memory strategies](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory-strategies.html)). There is no graph or entity strategy. |
| **Mem0** | An LLM extracts candidate facts from each turn and compares them with stored ones, then chooses ADD, UPDATE, DELETE or NOOP. Mem0g adds a graph of entities and relations. The paper reports +26% LLM-judge score over OpenAI memory on LoCoMo and about 2% more for the graph variant ([arXiv 2504.19413](https://arxiv.org/abs/2504.19413), Apr 2025). The ADD/UPDATE/DELETE/NOOP detail comes from a third-party description **(unverified against the paper)**. |
| **Letta (MemGPT)** | In-context *memory blocks* that the agent edits itself, plus archival and recall stores. A *sleep-time agent* rewrites the primary agent's blocks in the background ([Letta docs](https://docs.letta.com/guides/agents/architectures/sleeptime/index.md); [sleep-time compute, Apr 2025](https://letta.com/blog/sleep-time-compute)). Letta still labels sleep-time agents experimental. |
| **Zep / Graphiti** | A temporal knowledge graph with two timelines, event time and ingestion time. Edges carry validity intervals, and a contradicting fact invalidates the old edge instead of deleting it. Retrieval mixes semantic, keyword and graph traversal ([arXiv 2501.13956](https://arxiv.org/abs/2501.13956), Jan 2025; [graphiti repo](https://github.com/getzep/graphiti)). The `valid_at`/`invalid_at` field names come from a secondary source **(unverified)**. |
| **LangGraph / LangMem** | Semantic, episodic and procedural memory. Procedural memory is implemented as prompt optimisation. A background "memory manager" extracts memories between calls ([LangMem launch](https://blog.langchain.com/langmem-sdk-launch); [concepts](https://langchain-ai.github.io/langmem/concepts/conceptual_guide)). |
| **A-MEM** | Zettelkasten-style linked notes that the agent creates and that evolve as new notes link to old ones ([arXiv 2502.12110](https://arxiv.org/abs/2502.12110), Feb 2025) **(not re-checked)**. |
| **Anthropic memory tool** | The memory tool runs client side. Claude asks for file operations in a `/memories` directory and your code carries them out on storage you control. The docs say it is GA on the Messages API for Claude 4 and later models, with no beta header ([docs](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool), read 2026-12-28). This is the same pattern as your memory MCP server. |

**Benchmarks in 2026.** LoCoMo and LongMemEval are near saturation. Vendor scores are in the 90s, for
example Agent Zero Memory reports 95.6% on LongMemEval and 93.6% on LoCoMo
([arXiv 2608.29606](https://arxiv.org/abs/2608.29606), Aug 2026). Independent re-runs score far lower
**(unverified blog)**. The successors test
agents, not chat. **LongMemEval-V2** ([arXiv 2605.12493](https://arxiv.org/abs/2605.12493), May 2026)
has 451 questions over histories of up to 500 web-agent trajectories. A coding agent that searches
stored trajectory files (72.5%) beat the best RAG memory (48.5%). **MERIT**
([arXiv 2609.05441](https://arxiv.org/abs/2609.05441), v2 Dec 2026) is the most relevant result for
this project. Similarity-only retrieval handles *updated* facts badly (0.37–0.92), while a fact store
that overwrites old state reaches 0.80–1.00. Most failures came from agents acting on a stale value
even when the current one was in context. Presenting the same content in time order raised success
from 0.59 to 0.88.

### A2. RAG, memory, or both

RAG and memory solve different problems. RAG retrieves from a **curated, mostly static corpus**
that nobody writes during a case, such as regulations, typology guides or policy manuals. Memory is
**written by the system as it works** and changes over time. Your Mailo v1 design (Bedrock
Knowledge Bases for reference plus AgentCore Memory for experience) is still the standard split.
Agent Zero Memory takes the same idea further with three parallel stores (an episodic timeline, an
entity-event graph and a curated fact store), each with its own search.

What matters for AML:

- **Hybrid retrieval.** BM25 finds exact identifiers and jargon, and embeddings find paraphrases
  ("smurfing" vs "structuring"). Reciprocal rank fusion, `score = Σ 1/(k + rank)` with k ≈ 60, is the
  usual way to merge the two lists, because it needs no score calibration. SQLite can do it with
  FTS5 plus [sqlite-vec](https://simonwillison.net/2024/Oct/4/hybrid-full-text-search-and-vector-search-with-sqlite/)
  in one file. Small embedding models exist. bge-small-en-v1.5 has 33.4M parameters and 384-dimensional
  vectors, and a 4-bit GGUF build is about 29 MB. EmbeddingGemma has 308M parameters and runs in under
  200 MB of RAM when quantized ([Google, Sept 2025](https://developers.googleblog.com/en/introducing-embeddinggemma/)).
  A cross-encoder reranker helps in large corpora. Your memory holds hundreds to thousands of items,
  so a reranker isn't worth it yet.
- **Entity graphs.** AML is about accounts, owners, banks and counterparties, which is a graph
  problem. An LLM doesn't need to extract this graph from text. Your DuckDB transaction view *is* the
  graph, and the trusted part of an entity memory can be built from tool results deterministically.
  The LLM-extracted part (for example "these two accounts look like the same person") is where
  poisoning gets in.
- **Temporal validity.** MERIT and Graphiti point the same way. Store when a fact became true and
  when it stopped being true, supersede instead of deleting, and show facts in time order.
- **Consolidation and reflection.** Examples are AgentCore episodic reflections, Letta sleep-time and
  LangMem's background manager. In a regulated setting, the output of reflection should be a
  *candidate* that a person approves, which your promotion rule already requires.
- **Forgetting.** For AML, retention is set by law and not by relevance. PCMLTFA records and report
  copies are kept at least 5 years (FINTRAC LCTR, EFTR and STR pages, below). Privacy law also says
  not to keep personal data longer than needed. PIPEDA principle 4.5 is the usual reference
  **(not re-checked)**. Expiry should therefore run per item class, with a fixed review date.

### A3. Memory security

The attacks are a family now.
[MINJA](https://arxiv.org/abs/2503.03704) (2025) injects memory records through ordinary queries.
[AgentPoison](https://arxiv.org/abs/2407.12784) (NeurIPS 2024) plants triggered records in a RAG or
memory store (both arXiv ids from memory). OWASP lists the risk as ASI06 "Memory and Context Poisoning" in its
[Top 10 for Agentic Applications 2026](https://genai.owasp.org/agentic-applications-2026/asi06-memory-context-poisoning/).
One of its mitigations is to make approval forms show raw data, not agent summaries, which your
`show` lineage command already does. Three 2026 papers bear directly on your design:

1. **Lineage can be laundered.** Louck ([arXiv 2606.24322](https://arxiv.org/abs/2606.24322), June
   2026) shows that defences based on content and on lineage are both unsound when an agent
   *summarises* untrusted text, when a *trusted tool echoes* it back, or when an attacker
   *manufactures corroboration*. Existing defences let up to 68% of laundering attacks through. The
   paper argues that **binding origin at write time** is necessary, and pairs it with non-malleable
   information flow and corroboration that resists Sybil attacks. Its models are in TLA+, not a proof
   assistant.
2. **Forged reasoning.** FARMA ([arXiv 2607.05029](https://arxiv.org/abs/2607.05029), July 2026)
   poisons the agent's *remembered reasoning* instead of its facts, and beats A-MemGuard with up to
   100% success. This is the risk for any "lessons learned" or reflection memory.
3. **Enforcement costs autonomy, and labels alone are not enough.** Motwani
   ([arXiv 2611.36401](https://arxiv.org/abs/2611.36401), Nov 2026) tested 6 models with 150 planted
   items each. Shown labels that were not enforced still left 15% and 67% attack success on two models.
   Enforced gating stopped every attack. The cost was 3–14 points of unassisted task completion.

**How your design compares.** It is ahead of most published systems on the parts that matter here.
The label is computed and never chosen by the caller, labels only go down, taint applies on read,
the bank file has triggers, only a person promotes, and history is hash-chained. Louck's "trusted
tool echo" maps onto the self-reported-source gap that your own threat model names. A session
marked trusted that gets memo text through a *tool result* (not through memory) can write it as
`agent_inference`, and it is labelled trusted. Your proposed fix ("the tool server marks which
records carry free text") is the write-time origin binding the paper says is necessary. The gateway
already sees every result, so it should be the component that sets the taint. Only a person
promotes, so the "manufactured corroboration" path stays closed as long as nothing ever raises trust
because several untrusted items agree. FARMA matters for the episodic and reflection layer proposed
below. Stored reasoning has to stay a candidate whose cited evidence is re-checked, never trusted
guidance in its own right.

### A4. Proposed memory design for Mailo v2

The design keeps the four layers, adds two derived stores and one reference index, and changes
nothing about who may promote. All of it runs in SQLite on the 8 GB laptop.

| Store | Memory type | Written by | Read by | New? |
| - | - | - | - | - |
| `case` | working / short-term episodic | case agents until sealed | case agents | existing |
| `customer` | entity facts (semantic) | transaction analyst | in-case roles | existing, add validity |
| `entity_graph` | entity relations (semantic, temporal) | **deterministic builder from tool results**, plus analyst-asserted edges | transaction analyst, pattern specialist, verifier | **new** |
| `episodes` | long-term episodic | **built at `seal_case`** from the audit log, report and analyst decision | case lead, pattern specialist | **new** |
| `bank_knowledge` | semantic + procedural (playbooks) | person only | all investigating roles | existing, add `kind` |
| `analyst_prefs` | user preference | analyst only, with suggested candidates | lead, report writer | existing, add candidates |
| `reference` (RAG) | curated corpus | build script, hash-pinned | all investigating roles | **new** |

**What is extracted after each case.** At `seal_case` (it already exists), two extractors run:

1. **Episode record (mostly deterministic, like AgentCore EPISODIC).** It stores the alert, the
   typology the team named, the verifier's typology, whether they agreed, the analyst's decision
   (escalate or low priority), the evidence ids the final report cited, the tool-call sequence from
   the audit log, the counts of denied calls and of untrusted items, and the time taken. Nearly every
   field comes from records, so the episode is trusted wherever its inputs are. Accounts are stored
   as `<bank>:<account>` ids but shown redacted outside the case, with your existing `item_view`.
2. **Reflection candidate (LLM, after the episode).** It is one short "what worked / what to check
   next time" note, labelled `agent_inference`, citing the episode and evidence ids, and stored in a
   `candidates` queue, never in `bank_knowledge`. A person promotes it with the existing `promote`
   checks. Promoted procedures get `kind = "playbook"` and a typology tag, for example "for fan-out:
   pull counterparties first, then check timing." This is the procedural memory.
3. **Preference suggestions.** When the analyst edits a draft, the diff becomes suggested
   preferences ("leads with the money flow", "wants amounts in CAD"). Only `set_analyst_pref` applies
   them. This is USER_PREFERENCE with a human in the loop.

**Entity graph (the AML-specific part).** The graph has two tables.
`nodes(account, bank, first_seen, last_seen)` holds accounts.
`edges(src, dst, kind, n_tx, total_cad, first_ts, last_ts, valid_from, valid_to, recorded_at, case_id, source, label)`
holds relations. Kinds are `paid` (aggregated from transactions), `same_bank`, and analyst-asserted
`same_owner` or `controls`. `paid` edges are written by code from the transaction tool's results, so
they are `tool_result` with `derived_from` set to transaction ids, and trusted by construction. The
LLM can *propose* `same_owner` edges only as untrusted candidates. A recursive CTE answers k-hop
questions ("counterparties of counterparties within 30 days"). Case scope stays as it is, so an agent
sees only in-case accounts. For accounts outside the case it gets aggregates, for example "this
counterparty appeared in 2 earlier sealed cases, 1 escalated". Whether even that count is allowed is
a privacy decision, so give it its own Cedar permit (`memory_graph_crosscase`) and Lean theorem.

**Temporal rules (from MERIT and Graphiti).** Every customer fact and graph edge gets `valid_from`,
`valid_to` and `supersedes`. A newer trusted fact closes the old one's validity and never deletes it,
so history stays intact. Search results come back in time order with an "as of" date. Untrusted
customer notes expire (for example after 90 days) unless a trusted fact confirms them. That fixes
the "untrusted customer notes persist" limit in `core-memory.md`. Trusted items carry a 5-year
review date to match PCMLTFA record keeping.

**Retrieval.** Filters come first (layer, scope, validity, label), then BM25. Then:

1. Add an **AML synonym table** to query expansion (structuring/smurfing, layering, fan-in/fan-out,
   mule, round-tripping). It costs nothing to download.
2. Build a **50–100 query retrieval eval** from your seeded typologies and past cases. Measure
   recall@5.
3. Only if lexical recall falls short, add **bge-small-en-v1.5** (≈30 MB quantized, run with `nice`
   at 1 thread) through sqlite-vec, fused with RRF. Skip EmbeddingGemma and rerankers.

**Reference RAG.** Pin the FINTRAC pages cited in Part B, the FINTRAC ML/TF indicator pages and your
typology notes. Chunk them by section heading and store the URL, the section, the fetched date and a
SHA-256 hash. Agents cite `ref:<doc>#<section>`, and the citation checker resolves it just as it
resolves `tx:` ids. The reference store is trusted because a person curates it and nothing writes to
it at run time.

**How agents use it, and why investigations improve.** At the start of a case, the case lead reads
matching playbooks and the 3 most similar sealed episodes (by typology and graph features), so it
plans the delegations it found useful before. The transaction analyst queries the graph instead of
re-deriving counterparties with many tool calls. The verifier gets only `bank_knowledge`, `reference`
and graph edges built from records. That keeps ELMI-style independence, since it never sees episodes
or reasoning. You can measure the improvement. Run the same held-out alerts with memory empty and
with memory built from N earlier cases, and compare tool calls per case, verifier agreement, citation
pass rate and analyst edit distance. Write those measures down before the run, as with the headroom test's
frozen plan.

**Security changes.** (a) **Gateway-observed taint.** The tool server tags free-text fields such as
memos and news. When such a field reaches an agent, the gateway marks the session tainted and passes
that to the memory server. The agent no longer self-reports. (b) Trust never rises because sources
agree. (c) Reflections and playbooks stay candidates until promoted, and the citation checker
re-checks their cited ids at use time.

**Effort.** About 12–15 working days.

| Work | Days |
| - | - |
| Entity graph builder, tables and CTE queries | 2 |
| Episodes at seal, plus the candidate queue | 2 |
| Validity, supersede and expiry | 1 |
| Reference RAG index and `ref:` citations | 1.5 |
| Synonym table and retrieval eval | 1.5 |
| Optional embedding (bge-small) | +1 |
| Gateway-observed taint | 1.5 |
| Cedar permits, Lean export update, tests | 2 |
| Memory-on/off evaluation | 1–2 |

---

## Part B: Lean for real policies

### B1. Canadian rules precise enough to formalise

These are all from FINTRAC guidance pages, read 2026-12-28. "Same aggregation type" means the same
conductor, the same third party ("on behalf of") or the same beneficiary.

| Rule | Text (quoted from FINTRAC) | Deadline / retention |
| - | - | - |
| **Large cash transaction report (LCTR)** | "when you receive $10,000 or more in cash in a single transaction" and "2 or more amounts in cash that total $10,000 or more within a consecutive 24-hour window", where you know the same aggregation type applies. Foreign currency is converted at the Bank of Canada rate in effect at the time. There are exceptions for cash from a financial entity or public body. ([LCTR guidance](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lctr-doie/lctr-doie-eng)) | "within 15 calendar days after the day on which you receive the cash". Keep a copy "at least 5 years". |
| **24-hour rule** | The window is a "static 24-hour window" that the entity defines (example: "9 am Monday to 8:59 am Tuesday"). "The period cannot exceed 24 hours." "One transaction cannot overlap multiple 24-hour windows." Amounts of any size are aggregated, including those under $10,000. Where all aggregated transactions are the same, one report suffices; where some are shared, all overlapping reports are required. A person holding different roles (conductor in one, third party in another) is not aggregated unless the beneficiary matches. ([24-hour rule](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/24hour/1-eng), updated 2023-10-23, in force since 2021-06-01) | The window start and end must be in your policies and in a report field. |
| **Large virtual currency transaction report (LVCTR)** | "virtual currency in an amount equivalent to $10,000 or more in a single transaction", plus the 24-hour rule. Use "the exchange rate you establish in the normal course of your business", since the Bank of Canada publishes none. ([LVCTR](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/lvctr/lvctr-eng)) | "5 working days after the day on which you receive the amount" |
| **Electronic funds transfer report (EFTR)** | Initiating or finally receiving an "international electronic funds transfer of $10,000 or more in a single transaction", plus the 24-hour rule. Intermediaries do not report. ([EFTR](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/eft-dt/eft-dt-eng)) | "within 5 business days". Keep a copy at least 5 years. |
| **Travel rule** | When initiating an EFT, include "the name, address and account number or other reference number (if any)" of the requester, and the beneficiary's name, address and account number (if any). The same applies to VC transfers. When information is missing on receipt, "take reasonable measures to obtain that information". The page states no dollar threshold. ([Travel rule](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/travel-acheminement/1-eng), modified 2022-04-27) | Written risk-based policy on whether to allow, suspend or reject |
| **Suspicious transaction report (STR)** | "Reasonable grounds to suspect is the required threshold." "There is no monetary threshold." It covers attempted transactions as well as completed ones. ([STR guidance](https://fintrac-canafe.canada.ca/guidance-directives/transaction-operation/str-dod/str-dod-eng)) | "as soon as practicable" after you complete the measures that establish reasonable grounds, "treated as a priority". Keep a copy "at least 5 years after the day the report is sent". An older fixed 30-day limit was replaced **(date of change unverified)**. |
| **No disclosure (tipping off), PCMLTFA s.8** | FINTRAC's STR page says you may not inform anyone, including the client, of an STR's contents "if the intent is to prejudice a criminal investigation", whether or not one has begun. The statute (2017–2026 version, per search snippet) also covers disclosing *that* a report was made, is being made or will be made. Justice Laws shows a version boundary on 2026-03-17, so the current wording may differ **(unverified, check in a browser)**. | — |
| **Ministerial directives** | The Russia directive (issued 2024-02-24, updated 2025-03-22), the Iran directive (2020-07-25, updated 2025-11-17) and the DPRK directive (2017-12-09, updated 2025-03-22) are in force ([directives page](https://fintrac-canafe.canada.ca/obligations/directives-eng)). Per FINTRAC's [2026-07-15 advisory](https://fintrac-canafe.canada.ca/notices-avis/avs/2026-07-15-eng), every transaction from or bound for Iran is "a high-risk transaction" regardless of amount, and you must "report all such transactions to FINTRAC". DPRK and Russia transactions are high-risk, with identity verification, due diligence and records. | Directives are reviewed at least every 3 years |

**Recent law changes.** Bill C-12 received Royal Assent on 2026-03-26. It brought mandatory FINTRAC
enrolment, maximum penalties of $4M per violation for a person and $20M for an entity, and mandatory
compliance agreements. Bill C-15 got assent the same day. Bill C-2 (Strong Borders Act) was still at
second reading as of 2026-03-30. C-2 would ban accepting cash of $10,000 or more and ban third-party
cash deposits ([DLA Piper, 2026-03-30](https://www.dlapiper.com/en-us/insights/publications/2026/03/canada-aml-update-three-bills-make-major-amendments-to-the-pcmltfa)).
I did not check C-2's status after March **(unverified)**. If it passes, the cash ban becomes a
"must refuse" rule that is easy to formalise.

**Two things that matter for formalisation.**

1. **"Consecutive" vs "static".** The regulation (s.126, per search snippet) and the LCTR page say
   "24 consecutive hours" / "consecutive 24-hour window". The 24-hour rule guidance explains this as
   a *fixed, entity-defined* window that partitions time. It is **not a sliding window**. A sliding
   implementation would report more than the guidance asks. This is exactly the kind of ambiguity a
   formal model forces you to settle, and Lean can relate the two readings (theorem 7 below).
2. **Wording drifts between pages.** "Calendar days" (LCTR), "working days" (LVCTR) and "business
   days" (EFTR) differ, and the EFT page says "static" while the LCTR page says "consecutive". Make
   the day type a parameter and cite the page for each report type.

**Your Cedar comment overstates Canadian law.** `no-tipping-off.cedar` and `core-gateway.md` say
telling a customer about an investigation "is an offence ... Canada PCMLTFA s.8". As FINTRAC
describes it, s.8 is about disclosing an STR (or that one was or will be made) *with intent to
prejudice a criminal investigation*. Your policy is stricter than the law, which is fine as bank
policy, but the comment should say "stricter than s.8".

### B2. Prior work

- **Law in Lean (2025–26).** Lexifina translated all of IRC Title 26 into Lean and modelled 2025
  federal income tax ([blog, 2026-11-10](https://lexifina.com/blog/formalizing-the-us-tax-code)).
  An LLM did the translation, and the post says no lawyer or CPA has reviewed it. It found 138 real
  drafting faults out of 257 findings, each with a Lean certificate. The model matched PolicyEngine-US
  on 4,993 of 5,000 households and found bugs in two other open-source calculators. Its proofs run as
  a test suite on each new Code release, not as a runtime service. Smaller projects include
  [nlaanait/us-tax-lean](https://github.com/nlaanait/us-tax-lean) (IRC §351), [kavanaghpatrick/us-tax-code-lean](https://github.com/kavanaghpatrick/us-tax-code-lean)
  (Aristotle-assisted, coverage self-reported), [CraneQ](https://github.com/craneq-io/engine) and
  Pramaana Labs (commercial, claims unverified). I found **no Lean project for Canadian statutes**.
  If one exists, it is what you saw and I couldn't find it. Canada's Rules as Code work uses
  **Blawx** (s(CASP) logic programming, Jason Morris, with an Old Age Security Act demo) and OpenFisca
  ([OECD OPSI, Feb 2024](https://oecd-opsi.org/wp-content/uploads/2024/04/Rules-as-Code-in-Canada.pdf)).
- **Catala** ([arXiv 2103.03198](https://arxiv.org/abs/2103.03198), ICFP 2021) is a language built
  for statutes, with default logic for "unless" exceptions. It expressed sections of the US IRC and
  all of the French family benefits computation, and found a bug in the official implementation.
  France's income tax production moved to a different language, Mlang. Catala's exception handling
  suits the LCTR and LVCTR exemptions well. It has no proofs, though, so Lean is the better fit when
  you want theorems.
- **Financial regulation and AML specifically.** There is little. Azzopardi et al. wrote a
  controlled natural language for the UK and Gibraltar transpositions of the EU payment services,
  e-money and AML directives. There are SBVR proofs of concept for US AML, and a 2024 survey of three
  decades of formal methods in business-process compliance ([arXiv 2410.10906](https://arxiv.org/abs/2410.10906)).
  I found no Lean, Coq or Isabelle formalisation of AML reporting rules **(one search, not exhaustive)**.
  That gap is a portfolio opportunity.
- **Verified engines at run time.** Cedar is built by *verification-guided development*. Executable
  Lean models of the evaluator, authorizer and validator are proved correct, and the Rust engine is
  checked against them by differential random testing ([arXiv 2407.01688](https://arxiv.org/abs/2407.01688), 2024).
  The Rust code is not extracted from Lean. The symbolic compiler that reduces policies to SMT is
  verified in Lean ([SymCert](https://cdn.amazon.science/9f/c9/5d18658a41c48628b686493aa327/scipub-approval152134-46496997-symcert-verifying-smtbased-policy-analyses.pdf)).
  AWS **Automated Reasoning checks** (Bedrock Guardrails, GA August 2025) turn a policy document into
  logic and check LLM answers against it ([AWS](https://aws.amazon.com/about-aws/whats-new/2025/08/automated-reasoning-checks-amazon-bedrock-guardrails)).
  That is the closest product to "an agent whose compliance claims are checked". For your stack the
  practical route is a compiled Lean executable (`lake exe`) that speaks JSON over stdin/stdout,
  called from Python. Calling Lean as a library from Python is reported to be fragile
  ([Lean FFI reference](https://lean-lang.org/doc/reference/latest/Run-Time-Code/Foreign-Function-Interface/)).
  Lean's kernel checks the proofs, but its compiler is not verified. A claim like "Lean-compiled
  checker" is therefore "the code we proved things about, compiled by a trusted compiler".

### B3. Proposal: `AmlRules`, a verified reporting-obligations checker

**What to formalise.** Three rules are fully deterministic once the inputs are fixed: LCTR, LVCTR
and EFTR (single and 24-hour aggregate), with their exemptions and deadlines. The Iran directive's
"report all" rule is also deterministic. STR and the travel rule are formalised only as *structural*
facts (see the limits below).

**Model** (core Lean, no Mathlib, same as `lean/AmlPolicy`):

```lean
structure Txn where
  id : Nat; ts : Nat              -- minutes since epoch (IBM data is minute resolution)
  cents : Nat                     -- CAD cents, converted *before* Lean (trusted input)
  kind : Kind                     -- cash | vc | eft | other
  dir : Dir                       -- received | initiated
  international : Bool
  conductor : Party; onBehalfOf : Option Party; beneficiary : Party
  exemptBeneficiary : Bool        -- public body / large corp / pension fund

def windowOf (start : Nat) (t : Nat) : Nat := (t + 1440 - start % 1440) / 1440
def obligations (cfg : Config) (txs : List Txn) : List Obligation   -- report kind, key, window, txn ids, total
def deadline (cal : Calendar) : ReportKind → Day → Day              -- 15 calendar / 5 working / 5 business days
```

**Theorems to prove** (the ones that make it a "real" policy):

1. **Window partition.** Every timestamp is in exactly one window, and each window spans 1,440
   minutes. This is the guidance's "cannot overlap multiple windows".
2. **Completeness (never misses).** For any set S of same-kind transactions in one window that share
   a key, with total ≥ 1,000,000 cents (and not covered by an exemption), some obligation covers all
   of S.
3. **Soundness.** Every emitted obligation either has a total ≥ $10,000 or contains one transaction
   ≥ $10,000, and all its transactions share the kind, key and window.
4. **Boundary.** Exactly $10,000.00 is reportable ("or more"), and $9,999.99 alone is not.
5. **Coverage monotonicity.** Adding transactions never removes coverage. Any transaction reported
   for `txs` is still reported for `txs ++ more`.
6. **Order independence.** The result's coverage does not change when the input is permuted. This is
   what makes streaming or batching safe.
7. **Static vs sliding.** Static-window coverage is contained in sliding-window coverage, and
   (proved by a concrete counterexample) the containment is strict. The two readings of
   "consecutive" really differ.
8. **The structuring gap.** There are two cash deposits by the same conductor, 2 minutes apart,
   totalling $18,000, with **no** LCTR obligation, because they straddle a window boundary. Proving
   this in Lean shows that reporting rules are not structuring detection. Near-boundary splits go to
   a person as possible STR indicators.
9. **Exemption consistency.** An exempt-beneficiary aggregate of sub-$10,000 amounts produces no
   obligation, but any single amount ≥ $10,000 still does ("does not apply to any individual amount
   of $10,000 or more").
10. **Kind exclusivity.** No transaction gives both an LCTR and an LVCTR, and EFTR needs
    `international = true`.
11. **Deadlines.** The deadline is after the receipt day and monotone in it, and it skips non-working
    days in the given calendar.
12. **Directive.** Any Iran-linked transaction gets a directive obligation at any amount, and this is
    monotone.

Theorems 2, 3, 5 and 6 need induction over lists and lemmas about sums. That is the real work,
unlike your current `decide` proofs over a finite table. Expect about a week of proof effort without
Mathlib. Mathlib's download (several GB) is a bad fit for 8 GB of RAM, so add only Batteries if list
lemmas run short.

**How agents use it.** Add an MCP tool, `reporting_obligations(case_id)`, behind the gateway, with
action `read` for the transaction analyst, case lead and verifier. Python builds the CAD-cents
transaction list for the in-case accounts and calls the `lake exe amlrules` binary. The tool returns
obligations, deadlines, the binary's git SHA, the list of theorem names and an input hash. Each
obligation is also a **certificate**: its transaction ids and the sum, which the Python citation
checker re-adds on its own. "No obligation" answers can't carry a certificate, so they rely on
theorem 2. The report writer must cite `rule:<obligation id>` for any statement that something is
reportable, and the citation checker rejects a draft that claims an obligation the tool didn't
return. Filing is still a human action under `draft-only`. The tool tells the analyst what the law
requires, and the human files.

**How it fits with Cedar.** Cedar answers *who may do what* through the gateway. AmlRules answers
*what the law requires about these transactions*. They meet in three places. (a) The new tool gets
a catalog entry, so the existing exporter adds it to `Generated.lean`, and `least_privilege` covers
it. (b) Put both Lean projects in one Lake workspace and prove a link theorem: the only roles that
can read obligations are the three named, and none of them can file. (c) A Cedar rule can use rule
output as context. For example, the orchestrator may not mark a case `low_priority_for_review` while
`context.case.open_obligations > 0`, and the Lean table export proves that this holds.

**Running it on IBM HI-Small (be upfront about this).** The data is synthetic, with US-style amounts
in 15 currencies, and it has **no countries, no conductor separate from the account holder and no
international flag**. A demo has to (i) treat `payment_format = Cash` as cash received for
`to_account`, with conductor = `from_account`, (ii) treat `Bitcoin` as VC and `Wire` as EFT,
(iii) convert currencies with a pinned rate table, and (iv) add a synthetic `international` and
country flag in the injection/demo overlay. Call it "Canadian reporting rules applied to synthetic
data as a demonstration". The regulation's "if you know" condition becomes the linking the data
gives, and that assumption must be stated.

**What can't be formalised.** "Reasonable grounds to suspect" weighs facts, context and indicators
together (FINTRAC). "Reasonable measures" (third-party determination, missing travel-rule data),
"as soon as practicable", "knows" in the 24-hour rule, and the risk-based approach are all judgement.
What *can* be stated is their structure. STR has no threshold, attempted transactions count, the STR
clock starts when the measures are complete, and an agent never files. The Lean checker should
return judgement items as explicit `needs_human` flags (structuring near a window boundary, directive
high-risk transactions needing enhanced due diligence, missing travel-rule fields), never as
verdicts. The trusted base also includes currency conversion, the mapping from data to roles, the
calendar and Lean's compiler. Test these differentially against a plain Python reference
implementation with Hypothesis, the way Cedar's DRT does.

**Effort.** About 13–17 working days.

| Work | Days |
| - | - |
| Types, windows and obligations, executable | 2–3 |
| Theorems 1, 4, 7–12 (mostly `decide` or small proofs) | 2 |
| Theorems 2, 3, 5, 6 (induction) | 4–6 |
| Deadlines and calendar | 1 |
| JSON exe and Python MCP tool, gateway catalog, Cedar, exporter | 2 |
| Differential tests | 1 |
| Docs | 1 |

Theorems 2, 3, 5 and 6 are the riskiest part. If time runs short, check them by `decide` on bounded
inputs first, and say so.

