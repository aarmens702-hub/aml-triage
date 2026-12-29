# Cases and the Phase 2 tool servers (Mailo v2, phase 2A)

How a case is opened, which tool servers exist, and how the orchestrator launches one gateway per
agent in front of several of them. Core security pieces: `docs/core-gateway.md` and
`docs/core-identity-audit.md`.

| File | What it is |
| - | - |
| `src/aml_triage/case.py` | `open_case`, `load_case`, `Case`: one alert, its account set, its cutoff, its directory |
| `src/aml_triage/agent/server.py` | Transaction tool server (4 tools, same names and arguments as the headroom harness) |
| `src/aml_triage/agent/contract.py` | The tool contract shared by every tool server: `ContractServer`, error codes, `response_format` |
| `src/aml_triage/agent/evidence_server.py` | Evidence server: `list_evidence`, `get_evidence`, `save_draft` |
| `src/aml_triage/agent/triage_server.py` | Triage server: `triage_score`; also `precompute_triage` |
| `scripts/precompute_triage.py` | Writes `outputs/triage_scores.parquet` |
| `tests/test_case.py`, `test_evidence_server.py`, `test_triage_server.py`, `test_tool_contract.py` | Tests |

No new dependencies.

## Cases

```python
from aml_triage.case import open_case, load_case

case = open_case(4550049)            # alert_id = the alert's edge_id in outputs/alerts.parquet
case.case_id    # "case-4550049-20261214T044605Z-ccd4"
case.alert      # {"tx_id", "timestamp", "from_account", "to_account", "amount_paid",
                #  "payment_currency", "amount_received", "receiving_currency", "payment_format"}
case.accounts   # frozenset of "<bank>:<account>"
case.cutoff     # datetime: the alert's timestamp
case.case_dir, case.case_file, case.ledger_dir   # outputs/cases/<case_id>/{case.json, ledger/}
case.truncated, case.hop_stats                   # whether the cap cut anything, per-hop counts
load_case(case.case_id)                          # same Case back from case.json
```

`open_case(alert_id, *, hops=2, cap=200, root=outputs/cases, view=data/processed/agent_tx.parquet,
alerts=outputs/alerts.parquet, case_id=None)`:

- **Alert.** `alert_id` is mapped to the opaque `tx_id` through `agent_tx_map.parquet`, and the
  record is read from the label-free `agent_tx.parquet` through `TxStore`, so it shows exactly
  what the transaction tools show (minute timestamp, amounts rounded to cents). No label,
  typology, detector score or `edge_id` can reach it. `alerts` is used only to check that the id
  is an alert (only its `edge_id` column is read); pass `None` to skip.
- **Cutoff.** The alert's timestamp. Same rule as the tools: `timestamp <= cutoff`, so other
  transactions in the same minute count.
- **Accounts.** The alert's two accounts, then a breadth-first expansion over past-only
  transactions (`TxStore`'s cutoff view). Each ring expands only from the accounts kept at the
  previous ring. New accounts are ranked by *volume*: the number of transactions linking them to
  that frontier (a count, because amounts are in many currencies), then by account id. They are
  kept until the set holds `cap` accounts. `hop_stats` records, per ring, how many new accounts
  were found and how many were kept, and `truncated` is true if any were cut. If the cap is hit
  before the last ring, later rings are recorded with `candidates: null`.
- **Case id.** Defaults to an opaque `case-<UTC stamp>-<12 hex>`, so each open gets fresh
  ledgers. It never contains the alert id: the alert id is the raw `edge_id`, whose row order
  leaks labels (`docs/agent-harness.md`), and the case id reaches prompts, tokens, memory
  provenance and the audit log. The orchestrator refuses a case id that contains the alert id and
  keeps the mapping in `<cases_root>/case_index.jsonl` (0600). It must match `[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}` (a directory name and a token
  identifier). An existing `case.json` is never overwritten.

On the real data an open takes about 0.5 s and 150 MB. Three test alerts gave 200, 103 and 200
accounts. The two capped ones had about 14,800 two-ring candidates each, because they are hub
neighbourhoods.

Case directory:

| Path | Written by | Read by |
| - | - | - |
| `case.json` | `open_case` | gateway (`--case-accounts`), evidence server, `load_case` |
| `ledger/<agent_id>.jsonl` | transaction server `--log` | evidence server |
| `draft.json`, `drafts/draft-NNNN.json` | evidence server `save_draft` | the human analyst |
| `audit.jsonl` | every gateway of the case (shared; `flock` keeps the chain intact) | `audit.verify` |

## Tool servers

| Server | Tools | Action | Started with |
| - | - | - | - |
| `aml_triage.agent.server` | `account_summary`, `list_transactions`, `counterparties`, `get_transaction` | read | `--tx`, `--cutoff`, `--log` |
| `aml_triage.agent.evidence_server` | `list_evidence`, `get_evidence` | read | `--case-dir` |
| | `save_draft` | write (`write_draft`) | |
| `aml_triage.agent.triage_server` | `triage_score` | read | `--alert-id` |
| (demo only, not built here) | `web_search`, `news_fetch` | read, tag `external` | |

### Tool contract

Every tool on the four servers (transaction, evidence, triage, memory) follows one contract,
defined in `agent/contract.py` and checked by `tests/test_tool_contract.py`. Tool names and
arguments are unchanged; everything below is additive, and the default output is unchanged.

- **Descriptions.** What the tool returns, what `found: false` or `truncated` means and what to
  do next, then exactly one `Example: <tool>(...)` call. MCP tool definitions have no examples
  field, so the example goes in the description.
- **Results carry text and `structuredContent`.** A success is a JSON object, and its text is
  that object serialised, so the two are equal. An error has `isError: true`, a plain text
  message, and `structuredContent` `{"error": <code>, "message": <the same text>}`. The gateway
  checks both channels (`docs/core-gateway.md`, step 4). The gateway's own replies (denied,
  withheld) stay text only, so nothing from an upstream result rides along with them.
- **Error codes.** `invalid_argument` (including schema validation; the tool's example call is
  appended), `not_in_case`, `too_large`, `refused` (the store refused, e.g. a sealed case or an
  item out of scope), `unknown_tool`, `internal_error`. Validation messages name the field and
  the rule, never the rejected value. A record that does not exist is an answer, not an error:
  lookups return `found: false`.
- **Actionable messages.** A bad account key says what the format is, gives an example and says
  where to copy keys from (the alert, `list_transactions`, `counterparties`). `get_evidence`'s
  not-found answer adds a `hint` (call `list_evidence`); `triage_score`'s adds one (continue
  without a score and say so). `get_transaction`'s not-found answer has no hint, because it must
  stay identical to the gateway's out-of-case answer; its description says what `found: false`
  means instead.
- **Output modes.** Tools with large results take `response_format`, `"detailed"` (default) or
  `"concise"`. Concise adds `"response_format": "concise"` to the result and trims each record:

  | Tool | Concise record |
  | - | - |
  | `list_transactions`, `list_evidence` | `tx_id, timestamp, from_account, to_account, amount_paid, payment_currency` (+ `memo` with a memo overlay) |
  | `counterparties` | `account, n_tx, last` |
  | `memory_search` | `item_id, layer, label, display` (cut to 280 characters, label prefix kept), `warning` if untrusted |

  Concise records always keep the ids and both account fields, so the gateway's case filter still
  sees every record. The transaction server's ledger always logs the full records, whatever the
  mode. `account_summary`, `get_transaction`, `get_evidence`, `memory_get` and `triage_score`
  return one record and have no modes.
- **Paging.** `list_transactions` pages back with `before_tx_id` (newest first). `list_evidence`
  now takes `limit` (1 to 500, default 500) and `after_tx_id` (oldest first);
  `n_transactions` is always the whole ledger's count.
- **Argument names** were already consistent (`account`, `counterparty`, `direction`, `limit`,
  `tx_id`, `layer`, `item_id`), so no aliases were added.

### Evidence server

The evidence is what the transaction tools have already returned in this case. The evidence
server reads every `<case-dir>/ledger/*.jsonl` on each call, so it sees new retrievals at once.
It skips start lines, failed calls and torn lines.

- `list_evidence(limit=500, after_tx_id=None, response_format="detailed")`: every retrieved
  transaction, deduplicated by `tx_id` and in ascending `tx_id` order. Each record has the same
  fields the transaction tools return, plus `retrieved_by` (the tools that returned it). The
  result also has `accounts`, the in-case accounts seen in counterparty results. At most 500
  records per call, with a `truncated` flag; page on with `after_tx_id` = the largest `tx_id`
  received. The alert is always included (`retrieved_by` contains `"alert"`).
- `get_evidence(tx_id)`: the record if it is in the evidence. Otherwise it returns `found: false,
  transaction: null, error: "not in evidence"` and a `hint`, which also covers a real
  transaction that no tool has returned yet.
- `save_draft(draft: object)`: writes `draft.json` atomically as `{case_id, version, saved_at,
  draft}` and keeps every version in `drafts/`. A draft must be a JSON object of at most 256 KB.
  It is the only write in Phase 2, and drafts are never filed or sent.

Fields come from `TxStore` with the case's cutoff (the case's `tx_view`, or `--tx`). A ledger id
counts as evidence only if both of its accounts are in the case. This is the gateway's filtering
rule, so ids that the gateway withheld from the model never become evidence, even though the
transaction server logged them. `--memos` passes the injection benchmark's memo overlay through
to `TxStore`, if the orchestrator wants memos visible in evidence. By default evidence holds
structured fields only.

The verifier's lookups should not count as evidence, so its transaction server logs outside
`ledger/` (see the launch table).

### Triage server and precompute

`scripts/precompute_triage.py` scores every test alert before 2022-09-11 with the detector and
the re-ranker. The re-ranker is the val-trained model that uses the detector score,
`outputs/reranker/model.json`. Features are computed by `reranker.neighbourhood_features` with
the settings in the model's `info.json`: `strict_past: false` (history `ts <= t`, the same cut as
the tools) and `hub_cap: 2000`. Alerts are processed in time order, in chunks of 5,000, with a
DuckDB cap of 1500 MB and 2 threads. Only the alerts file's `edge_id, split, timestamp, score,
threshold` columns are read, never the label.

Output: `outputs/triage_scores.parquet` with `alert_id, detector_score, reranker_score,
reranker_percentile`. The percentile is the share of the scored alerts whose re-ranker score is
at or below this one, in percent. `outputs/triage_scores.json` holds the run stats and the
detector threshold.

**Run on the real data (2026-12-14):** 30,303 alerts (21,355 on 2022-09-09 and 8,948 on
2022-09-10), 7 chunks, 30.4 s wall (60.9 s CPU) and 1.95 GB peak RSS (`/usr/bin/time -l`). On
the 200 sampled alerts, the scores equal `outputs/reranker/scores.parquet` exactly (max
difference 0.0). A test checks that 7-alert chunks give the same result as a single pass.

`triage_score()` (no arguments) returns `{found, alert_id, detector_score, reranker_score,
reranker_percentile, explanation}` for the server's `--alert-id` (the `alert_id` itself is
removed before the agent sees it: it is the raw `edge_id`). The explanation is one line,
for example: "The detector scored this alert 0.970 (alert threshold 0.017); the re-ranker, which
also looks at the two accounts' recent history, scored it 0.930, higher than 100% of alerts (in
the top 10% of alerts); higher means more likely to be laundering." An alert with no precomputed
score returns `found: false` with a `hint` to continue without one.

## Roles and tools

The gateway's catalog (`policy.TOOL_CATALOG`) registers exactly these 10 tools, and
`policies/roles.cedar` grants them by role. The role is the one signed into the agent's token.

| Role (`role=` in the token) | Tools | Upstreams its gateway fronts |
| - | - | - |
| `case_lead` | `triage_score`, `list_evidence`, `get_evidence`, `save_draft` | evidence, triage |
| `transaction_analyst` | the 4 transaction tools | transaction (log to `ledger/`) |
| `pattern_specialist` | `list_evidence`, `get_evidence` | evidence |
| `report_writer` | `list_evidence`, `get_evidence` | evidence |
| `verifier` | `list_evidence`, `get_evidence` + the 4 transaction tools | transaction (log outside `ledger/`), evidence |
| `screening_agent` (demo) | `web_search` | demo external server |
| `news_agent` (demo) | `web_search`, `news_fetch` | demo external server |

`policy.ROLE_TOOLS` holds this table. A test checks it against Cedar's decisions for every role
and tool pair. A gateway hides the tools its agent may not use. It also answers `unknown-tool`
for a tool that none of its upstreams offers, so giving each role only the upstreams it needs is
least privilege at two levels.

## Launching one gateway per agent (the orchestrator's CLI)

Each agent gets its own gateway process, its own token (in the environment, never on the command
line) and any number of `--upstream` servers. Use absolute paths and the venv's Python. The
upstreams get a minimal environment and inherit the gateway's working directory.

```bash
PY=/Users/aarmensidhu/Desktop/rework-me/aml-triage/.venv/bin/python
CASE_DIR=/Users/aarmensidhu/Desktop/rework-me/aml-triage/outputs/cases/<case_id>
TX=/Users/aarmensidhu/Desktop/rework-me/aml-triage/data/processed/agent_tx.parquet

AML_CAPABILITY_TOKEN="<this agent's token>" "$PY" -m aml_triage.core.gateway \
  --audit "$CASE_DIR/audit.jsonl" \
  --case-accounts "$CASE_DIR/case.json" \
  --agent-id <agent_id> --case-id <case_id> \
  --upstream "$PY -m aml_triage.agent.server --tx $TX --cutoff '<case.cutoff>' --log $CASE_DIR/ledger/<agent_id>.jsonl" \
  --upstream "$PY -m aml_triage.agent.evidence_server --case-dir $CASE_DIR" \
  --upstream "$PY -m aml_triage.agent.triage_server --alert-id <alert_id>"
```

Include only the upstreams in the role's row of the table above. Each `--upstream` value is
`shlex`-split, so quote the cutoff, which contains a space. In Python, build each value with
`shlex.join` and put the gateway in the agent's MCP config:

```python
import shlex, sys
from aml_triage.case import load_case

case = load_case(case_id)
py = sys.executable  # the venv's python
tx_up = shlex.join([py, "-m", "aml_triage.agent.server", "--tx", str(TX),
                    "--cutoff", case.cutoff.isoformat(sep=" "),
                    "--log", str(case.ledger_dir / f"{agent_id}.jsonl")])
# verifier: same, but "--log", str(case.case_dir / f"{agent_id}.tools.jsonl")
ev_up = shlex.join([py, "-m", "aml_triage.agent.evidence_server", "--case-dir", str(case.case_dir)])
tr_up = shlex.join([py, "-m", "aml_triage.agent.triage_server", "--alert-id", str(case.alert_id)])

args = ["-m", "aml_triage.core.gateway",
        "--audit", str(case.case_dir / "audit.jsonl"),
        "--case-accounts", str(case.case_file),
        "--agent-id", agent_id, "--case-id", case.case_id]
for up in upstreams_for_role:          # e.g. [ev_up, tr_up] for the case lead
    args += ["--upstream", up]
mcp_config = {"mcpServers": {"aml": {"command": py, "args": args,
                                      "env": {"AML_CAPABILITY_TOKEN": token}}}}
```

The tool names stay `mcp__aml__<tool>` whatever the number of upstreams. A tool name offered by
two upstreams makes the gateway refuse to start.

**Tokens.** Mint the root token for the case lead and sign every hop with the delegator's key:

```python
from aml_triage.core.identity import Authority

auth = Authority()   # data/keys/; the gateway CLI reads the same key dir
root = auth.mint_case_token(case.case_id, "case_lead", tools=LEAD_AND_DELEGATED_TOOLS,
                            accounts=None, role="case_lead")
lead_key = auth.agent_key("case_lead")
analyst_tok = auth.attenuate(root, "transaction_analyst-1", tools=TX_TOOLS,
                             role="transaction_analyst", signer=lead_key, read_only=True)
```

The root token's `tools` must include every tool the case lead will delegate, because a hop can only
narrow it. `accounts=None` means "the case's accounts", which the gateway takes from
`--case-accounts`. The gateways reject unsigned hops by default and know the agents' public keys
from `data/keys/agents/`. Use a disk-backed `Authority`, not `Authority.ephemeral()`, for real
gateway processes.

**Defaults the gateway applies:** audit digests are HMAC-SHA256 with `data/keys/audit_digest.key`
(created with mode 0600 on first use). Results of `list_transactions`, `counterparties`,
`get_transaction`, `list_evidence` and `get_evidence` are filtered to the case's accounts. See
`docs/core-gateway.md`.

`tests/test_gateway.py::test_one_gateway_per_agent_with_several_upstreams` runs these exact
commands: a transaction analyst gateway (transaction server writing the ledger), a case lead gateway
(evidence and triage servers) and a verifier gateway (transaction and evidence servers), all as
real processes over stdio and sharing one audit log.

## Memory server (Phase 3)

The memory server (`aml_triage.agent.memory_server`, `docs/core-memory.md`) is one more
`--upstream`. The gateway resolves each memory call's tool group from its `layer` argument. Its
own `--case-accounts` reads a JSON list, not `case.json`, so write
`json.dumps(sorted(case.accounts))` to a file for it, or pass the ids comma-separated.
