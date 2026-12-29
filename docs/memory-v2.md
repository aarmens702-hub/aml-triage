# Memory v2 (architecture-v3 piece #4)

Built 2026-12-28 by swarm-2 agent G from `docs/research/memory-and-lean-policies.md` Part A4 and
`docs/architecture-v3.md` ("human review is optional"). Four additions to `core/memory.py`'s four
layers, all SQLite on the laptop, no model calls, no new dependencies:

| Piece | Where | Written by | Trust |
| - | - | - | - |
| Time validity on customer facts | `core/memory.py` (additive) | the transaction analyst, as before | trust level rules unchanged; an untrusted fact can't close a trusted one |
| Entity graph | `core/entity_graph.py`, `<memory>/entity_graph.sqlite` | **code** from transaction tool results; analysts assert edges; agents only *propose* | `paid` edges trusted by construction; asserted edges trusted (person); proposals always untrusted candidates |
| Episodes | `core/episodes.py`, `<memory>/episodes.sqlite` | **code** at seal, from `report.json` + `audit.jsonl` + `case.json` | trusted only if every input is; LLM reflections always untrusted candidates |
| Reference corpus (Mailo's RAG) | `core/reference_store.py`, `reference/*.md` + `MANIFEST.json`, `<memory>/reference.sqlite` | a person curates and pins; a build script indexes | trusted (curated, read-only) |

Tests: `tests/test_memory_v2.py` (validity, migration, v2 tool specs, Cedar), `test_memory_v2_graph.py`,
`test_memory_v2_episodes.py`, `test_memory_v2_reference.py` (91 tests). The existing 124 memory
tests pass unchanged.

The promotion rule from architecture v3 holds in every mode: code-derived trusted facts (paid
edges, episodes) are stored automatically; LLM-written items (edge proposals, reflections) stay
candidates; untrusted items are never promoted. There is no promote path for proposals or
reflections at all (`EpisodeStore.promote_reflection` always raises `PromotionRefused(untrusted)`,
and a SQLite trigger refuses any candidate edge becoming `active`). A person who agrees with one
writes their own edge (`add_edge`) or playbook (`MemoryStore.add_knowledge`) from the records.

## 1. Time validity on customer facts (`core/memory.py`)

- **Columns** (all layers get them; only customer facts use them): `valid_from`, `valid_to`,
  `supersedes`, `superseded_by`, `expires_at`, `review_at`, `confirmed_by`, `closed_reason`,
  `closed_at`. `valid_*` is event time; `created_at` stays ingestion time; `closed_at` records when
  a closure was written. All times are normalised to one UTC ISO format (`norm_ts`) so they compare
  as strings.
- **Write.** `write(..., valid_from=None, supersedes=None)` (keyword-only, so existing calls are
  unchanged). `valid_from` defaults to now and may not be in the future. Untrusted facts get
  `expires_at = created_at + UNTRUSTED_TTL_DAYS` (90); trusted facts get `review_at = created_at +
  TRUSTED_REVIEW_YEARS` (5, PCMLTFA record keeping).
- **Supersession, not deletion.** `supersedes=<id>` closes the old fact in the same transaction
  (`valid_to = new.valid_from`, `superseded_by`, `closed_reason = superseded`) and logs a
  `supersede` history row. Refused when the old fact is not current (`not_current`), is about
  another account (`account`), is out of scope (`NotFound`), would start after the new one, or when
  an **untrusted fact would close a trusted one** (`would_downgrade`: a memo can't retire a
  record-backed fact). `edit` refuses closed facts (`closed`). `fact_history(id)` walks the chain.
- **Current by default, time ordered.** `search(..., current_only=True, order="relevance",
  as_of=None)`: on the customer layer superseded and expired facts are left out by default (MERIT:
  stale values cause most failures). `as_of` returns what was valid then. `order="time"` sorts hits
  oldest first. `facts(scope, account, query, as_of)` returns a `FactsResult` (time-ordered, `as_of`
  date, `to_view(scope)` with `untrusted_count`).
- **Expiry.** An untrusted, unconfirmed note past `expires_at` is treated as expired at read time
  (`MemoryItem.status()`), and `expire_unconfirmed(now, actor)` (CLI `expire`) records the closure
  (`closed_reason = expired`, kept). `confirm(item, confirming_item, actor)` stops expiry when a
  trusted, current, untainted fact about the same account backs the note; the note **stays
  untrusted** (trust never rises because sources agree) and still can't be promoted.
  `due_for_review(now)` (CLI `due-review`) lists trusted facts past their 5-year review date.
- **Triggers.** Each validity column is set-once (`items_<col>_set_once`), and a closed fact's text
  and lineage can't change (`items_closed_is_history`). Items stay undeletable.
- **Migration.** On open, missing columns are added with `ALTER TABLE`, then customer facts with no
  `valid_from` get `valid_from = created_at` and their expiry / review dates counted from
  `created_at`, in one transaction with one `migrate_validity` history row. Idempotent. Old
  untrusted notes older than 90 days therefore become expired on first open (tested). Case,
  bank-knowledge and preference rows are not touched (sealed/immutable triggers stay intact).
- **Also added:** `case_label_counts(case_id)` (for episode labels), `chain_append`/`chain_verify`/
  `HISTORY_SQL` (the history chain shared with the new stores; `MemoryStore._history` now calls
  `chain_append`, same hash format), `private_connect`, `norm_ts`, `MEMORY_V2_TOOLS` and
  `memory_v2_tool_spec`.

## 2. Entity graph (`core/entity_graph.py`)

- **Built by code only.** `ingest_records(records, case_id, case_accounts)`,
  `ingest_tool_result(tool, result, ...)` (only `list_transactions`, `get_transaction`,
  `get_evidence`, `list_evidence`) and `ingest_ledger(<case>/ledger, ...)` (uses each line's
  label-free `records`). Each record is validated (int `tx_id`, `<bank>:<account>` ids, ISO
  timestamp, numeric amount, plain currency/format); memo text and other fields are dropped. A
  transaction seen again with different fields raises `GraphConflict` and the whole batch rolls
  back. No agent tool reaches these methods.
- **Tables.** `graph_tx` (immutable), `nodes` (bank, first/last seen; `same_bank` is this column,
  not a stored edge), `edges` (`paid` aggregated per ordered pair with `n_tx`, per-currency
  `totals`, `valid_from`/`valid_to` = first/last payment, `recorded_at`; `same_owner`/`controls`
  asserted or proposed), `graph_cases`, hash-chained `history`. Triggers: paid edges must be
  `tool_result`/trusted/`graph_builder`; asserted edges must be human+trusted+active or
  agent+untrusted+candidate; identity fixed; trust levels down-only; candidates never become active;
  retracted/rejected edges are history; nothing is deleted.
- **Queries (recursive SQL).** `neighbours(account, scope, hops<=3, direction out|in|both, since,
  until, include_candidates)` = BFS by `WITH RECURSIVE` over window-filtered paid transactions plus
  active asserted edges; nearest first; each node lists the edges from the previous ring with label,
  totals and up to 10 citable `tx:` ids. `flow_paths(src, dst, scope, max_hops<=4, since, until)` =
  time-respecting paths (each payment at or after the previous one); `dst == src` finds cycles.
  `edges_of`, `edge`, `candidates` (review screen), `crosscase` (counts from episodes only).
- **Case scope.** With a `Scope`, walks stay inside the case's accounts; out-of-case neighbours are
  never named, only counted (`withheld_out_of_case`). Edge views go through `redact_payload`, so a
  candidate written in another case loses its case id and author.
- **Agent write.** `propose_edge(scope, src, dst, kind, rationale, derived_from)`: both accounts in
  case, refs must be real graph transactions; always `untrusted`/`candidate`; tainted sessions are
  marked. Not followed unless `include_candidates`, and then `untrusted_count > 0`.
- **People.** `add_edge` (refuses agent ids and untrusted refs), `retract_edge`, `reject_candidate`.
- **Currency.** Totals stay per currency; CAD conversion waits for the pinned rate table (piece #6).

## 3. Episodes (`core/episodes.py`)

- `build_episode(case_dir, memory=, review_mode="none", analyst_decision=None,
  untrusted_inputs=())` reads `report.json`, `case.json` and `audit.jsonl` (chain verified with
  `core.audit.verify`). Fields: typology and all typology views, verifier typology and agreement,
  recommendation and its source, cited tx ids, open-issue count, revised, triage percentile, case
  accounts, tool sequence (`seq`, role, tool, decision), tool-call / denial / delegation counts,
  duration from the audit timestamps, memory counts, and `pinned` (report SHA-256, audit head,
  chain ok). `analyst_decision` is accepted only with review on.
- **Trust level reasons** (any one makes it untrusted): `audit_chain_broken`, `audit_case_mismatch`,
  `raw_arm`, `memo_overlay`, `stub_tools`, `untrusted_memory_in_case` (any untrusted or
  session-tainted item written in the case), `memory_not_checked`, `caller:<reason>` (for example
  gateway-observed taint once piece #5 exists).
- `EpisodeStore.seal_and_record(memory, case_dir)` seals the case's memory, then records;
  `record_from_case` refuses an unsealed case. One immutable episode per case.
- `similar(scope, typology, limit<=10, include_untrusted=False, use_accounts=False)`: other cases'
  episodes, same typology, trusted only by default; views drop case id, alert id, accounts, cited
  ids (`n_cited_tx` instead) and the pin, and are redacted. `use_accounts` ranks by shared accounts,
  which leaks cross-case overlap, so pair it with the crosscase permit only.
- **Reflections.** `add_reflection(scope, episode_id, text, derived_from)`: own case only, cites the
  episode, `tx:` refs must be ones the report cited (FARMA); stored `untrusted`/`candidate`;
  `reflections()` and `reject_reflection()` are for the human screen; no agent tool reads them.

## 4. Reference corpus (`core/reference_store.py`, `reference/`)

- **Corpus.** Eight Markdown files: `fintrac-lctr`, `fintrac-24-hour-rule`, `fintrac-lvctr`,
  `fintrac-eftr`, `fintrac-travel-rule`, `fintrac-str` (with s.8 tipping off),
  `fintrac-ministerial-directives`, `amlworld-typologies` (the eight patterns plus none/unsure,
  copied from the repo prompts, citing Altman et al., arXiv 2306.16424). Front matter carries
  `source_url`, `accessed: 2026-12-28` and a `summary_note`. **Honest provenance:** the FINTRAC
  summaries were written from the research brief's Part B (whose author read the pages on
  2026-12-28), not from a fresh read of each page; quoted phrases are FINTRAC's as quoted there.
  34 sections in all.
- **Pinning.** `MANIFEST.json` holds every file's SHA-256. It is currently pinned by
  `unreviewed-draft`: **Aarmen should read the eight files, then re-pin with
  `python -m aml_triage.core.reference_store pin --by aarmen`** so the corpus counts as
  person-curated. `build_index` refuses missing, changed or unlisted files and writes a new index
  file atomically, mode 0400, with the manifest hash in `meta`; `verify` re-checks.
- **Search.** FTS5 over heading/text/title (BM25 weights 2/1/0.5, porter). Query expansion from
  the `synonyms` table (18 AML groups: structuring/smurfing, layering, fan-in/fan-out, mule,
  round-tripping, LCTR/LVCTR/EFTR/STR, tipping off, travel rule, deadlines, retention, directives,
  aggregation). Example: "smurfing" is not in the corpus and finds nothing without expansion; with
  it, the 24-hour-rule section comes back.
- **Citations.** `ref:<doc>#<section>` (`CITE_REF_RE`); `resolve(ref)` and
  `check_citations(text)` for the checker.
- **Embedding hook.** `ReferenceStore(vector_search=fn)` where `fn(query, k) -> [ref ids]`;
  results are fused with `rrf_merge` (k = 60); unknown refs from the hook are dropped. Not wired:
  add bge-small through sqlite-vec only if the recall eval shows a gap.
- Opened `mode=ro` with `PRAGMA query_only`; no write path.

## Integration

**Applied 2026-12-29 (wiring round W2):** the memory server tools below are served by
`agent/memory_server.py` (`V2_TOOL_NAMES`, flags `--graph-candidates` and
`--reference-index`; tests `tests/test_memory_server_v2.py`), taint on read from
`untrusted_count`, and `graph_neighbours` only has an `include_candidates` argument at all when
launched with `--graph-candidates`. `episode_reflect` answers `refused` until the case has a
sealed episode. Episodes no longer store the alert id (the raw `edge_id`, a label leak): the
`alert_id` column is always NULL. Bitcoin amounts in `graph_tx` and edge totals keep 8 decimals.
Account ids everywhere are now aliases (docs/agent-harness.md, "Account aliases"); the memory
regexes match both shapes. The existing `outputs/memory` stores held no customer facts or case notes
(only 3 seal history rows, no account ids), so there was nothing to migrate: they start fresh on
aliases. `outputs/memory/reference.sqlite` is built (34 sections, still pinned by
`unreviewed-draft`, decision 3).

Originally (2026-12-28) none of these were applied: I did not edit `agent/memory_server.py` (agent B's), `core/gateway.py`,
`core/policy.py`, `policies/*` or `assistant/*`.

### Behaviour change already live

`MemoryStore.search` now leaves superseded and expired customer facts out by default, so
`memory_search(layer="customer")` in the existing server stops returning them. Old untrusted
customer facts older than 90 days become expired on the first open after this change. This is the
intended MERIT/"untrusted notes persist" fix; flag it if the dashboard relies on seeing them.

### Memory server tools to add (in `agent/memory_server.py`, by its owner)

All take the session `Scope` fixed at launch. Return each result as below, and **taint on read
from the dict**: if `result["untrusted_count"] > 0`, set the session tainted exactly as `seen()`
does for items (the existing `seen` takes `MemoryItem`s only).

| Tool | Calls | Notes |
| - | - | - |
| `memory_facts(account?, query?, as_of?, limit<=10)` | `store.facts(scope, ...).to_view(scope)`; call `seen(res.items)` | customer group; time-ordered with `as_of` |
| `graph_neighbours(account, hops=1, direction="both", since?, until?, include_candidates=false)` | `EntityGraph(dir).neighbours(account, scope, ...)` | honour `include_candidates` only when launched with a new `--graph-candidates` flag (case lead, pattern specialist); force it off for the verifier |
| `graph_paths(src, dst?, max_hops=3, since?, until?)` | `flow_paths(src, dst, scope, ...)` | |
| `graph_propose_edge(src, dst, kind, rationale, derived_from)` | `propose_edge(scope, ...)` | write; `kind` in `same_owner`, `controls` |
| `graph_crosscase(account)` | `crosscase(account, scope, EpisodeStore(dir))` | counts only |
| `episode_search(typology?, limit=3)` | `EpisodeStore(dir).similar(scope, typology, limit=limit)` | never `include_untrusted` from the model; `use_accounts` only if crosscase is permitted |
| `episode_reflect(text, derived_from)` | `add_reflection(scope, store.for_case(scope.case_id)["episode_id"], ...)` | case lead only, after seal |
| `reference_search(query, limit=5)` / `reference_get(ref)` | `ReferenceStore(index).search/get` | needs `--reference-index` (default `outputs/memory/reference.sqlite`) |

Map `NotFound` to `not_in_case`, `MemoryDenied`/`PromotionRefused` to `refused`, `ValueError` to
`invalid_argument`, like the existing tools. `memory_tool_spec` already handles the three v1 tools.

### Gateway (`core/gateway.py`)

```python
from aml_triage.core.memory import MEMORY_V2_TOOLS, memory_v2_tool_spec

if tool in MEMORY_TOOLS:
    spec = memory_tool_spec(tool, args)
elif tool in MEMORY_V2_TOOLS:
    spec = memory_v2_tool_spec(tool)
else:
    spec = tool_spec(tool, self.catalog)
```

and in `filter_result` treat v2 tools as memory (`memory = tool in MEMORY_TOOLS or tool in
MEMORY_V2_TOOLS`) so `redact_payload` runs on them too. `visible()` can use
`[memory_v2_tool_spec(tool)]`. Without these lines every v2 tool gets no group and Cedar denies it
(tested: `test_v2_tools_are_denied_by_the_current_repo_policies`).

### Catalog (`core/policy.py`)

Nothing needed if the gateway routes as above. If the catalog must list every tool, add each v2
name as `ToolSpec("read", ())` / `ToolSpec("write_draft", ())` placeholders that deny on their own.

### Orchestrator (`assistant/orchestrator.py`, seal)

Replace the bare `seal_case` in `_seal_memory` with:

```python
from aml_triage.core.entity_graph import EntityGraph
from aml_triage.core.episodes import EpisodeStore

with EntityGraph(self.memory_dir) as g:
    g.ingest_ledger(self.case_dir / "ledger", case_id, self.case.accounts)
with EpisodeStore(self.memory_dir) as eps:
    ep = eps.seal_and_record(MemoryStore(self.memory_dir), self.case_dir, by="orchestrator",
                             review_mode=cfg.review)  # untrusted_inputs=[...] once piece #5 lands
```

`report.json` must be written before this call (episodes pin its hash). Optionally ingest live, per
tool result, from the tool server's ledger so the graph is usable mid-case. Add `episode_search`,
`memory_facts`, `graph_*` and `reference_*` to each role's token `tools` per the matrix below; the
case lead may get one `episode_reflect` call after seal. Prompts: cite `ref:<doc>#<section>` for
rules, treat `[UNTRUSTED]` graph candidates and episodes as claims.

### Checker (`assistant/checker.py`)

Resolve `ref:` citations with `ReferenceStore.check_citations(narrative)`; an unknown `ref:` id is
an open issue, like an unknown `tx:` id.

### Policy matrix (what the block below permits)

| Role | facts | graph read | propose | crosscase | episodes | reflect | reference |
| - | - | - | - | - | - | - | - |
| case_lead | yes | yes | | yes | yes | yes | yes |
| transaction_analyst | yes | yes | yes | | | | yes |
| pattern_specialist | yes | yes | yes | | yes | | yes |
| report_writer | yes | | | | | | yes |
| verifier | | yes (records only) | | | **forbid** | | yes |
| screening / news | | | | | | | (news: forbid) |

`crosscase` is a privacy decision (research brief): drop `memory-v2-graph-crosscase` to switch it
off. The schema needs no change (new ToolGroup ids only). `tests/test_memory_v2.py` loads the block
below from this file and checks the matrix, case scope, read-only tokens and the forbids, so keep
the fence tag `cedar memory-v2` if it is edited. `test_policy.py`'s expected-id check already skips
`memory-*` ids.

### Cedar permits (`policies/memory-v2.cedar`, proposed)

```cedar memory-v2
// Memory v2 (docs/memory-v2.md). The gateway resolves each v2 tool to one fixed ToolGroup
// (core.memory.memory_v2_tool_spec). memory_facts uses memory_customer, so the existing
// memory-customer-read permit covers it.

// Entity graph: paid edges are built by code from records, so the verifier may read them too
// (they are evidence, not another agent's reasoning). Candidates are hidden from it by the
// server (see Integration), not by policy.
@id("memory-v2-graph-read")
@reason("this role may read the entity graph built from transaction records")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_graph")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "verifier"]
    .contains(principal.role)
};

// Proposing same_owner / controls edges: stored only as untrusted candidates.
@id("memory-v2-graph-propose")
@reason("this role may propose an entity relation as an untrusted candidate")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"memory_graph")
when { ["transaction_analyst", "pattern_specialist"].contains(principal.role) };

// Cross-case aggregate (counts only). A privacy decision: only the case lead, and only counts.
@id("memory-v2-graph-crosscase")
@reason("the case lead may see how many earlier sealed cases covered an in-case account")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_graph_crosscase")
when { principal.role == "case_lead" };

// Episodes of earlier sealed cases: the lead (planning) and the pattern specialist.
@id("memory-v2-episodes-read")
@reason("this role may read redacted episodes of earlier sealed cases")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_episodes")
when { ["case_lead", "pattern_specialist"].contains(principal.role) };

// The lead writes one reflection candidate for its own case's episode (always untrusted).
@id("memory-v2-episodes-reflect")
@reason("the case lead may attach an untrusted reflection candidate to its own episode")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"memory_episodes")
when { principal.role == "case_lead" };

// Reference corpus (curated FINTRAC summaries and typologies): every investigating role.
@id("memory-v2-reference-read")
@reason("investigating roles may read the curated reference corpus")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_reference")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "report_writer", "verifier"]
    .contains(principal.role)
};

// The reference corpus is never written by an agent.
@id("memory-v2-reference-no-write")
@reason("no agent may write the reference corpus")
forbid (principal, action, resource in ToolGroup::"memory_reference")
unless { action == Action::"read" };

// ELMI independence: the verifier never sees earlier cases' reasoning or outcomes.
@id("memory-v2-verifier-no-episodes")
@reason("the verifier re-checks independently and may not read episodes")
forbid (principal, action, resource)
when {
  principal.role == "verifier" &&
  (resource in ToolGroup::"memory_episodes" || resource in ToolGroup::"memory_graph_crosscase")
};

// The untrusted zone gets no v2 memory either.
@id("memory-v2-no-untrusted-zone")
@reason("agents in the untrusted zone may not use investigation memory")
forbid (principal, action, resource)
when {
  principal.role == "news_agent" &&
  (
    resource in ToolGroup::"memory_graph" ||
    resource in ToolGroup::"memory_graph_crosscase" ||
    resource in ToolGroup::"memory_episodes" ||
    resource in ToolGroup::"memory_reference"
  )
};
```

## Not done (left for later)

- Embedding retrieval and the 50-100 query recall eval (hook and RRF are in place).
- `bank_knowledge.kind = playbook`, preference suggestions from draft diffs, the offline
  "dreaming" pass, the memory-on/off evaluation.
- A Lean theorem for the crosscase permit.
- Finding 8: the memory server could now check `tool_result` items' `tx:` refs against `graph_tx`
  (in-case, seen) instead of accepting any id.
- FINTRAC ML/TF indicator pages are not in the corpus yet.
