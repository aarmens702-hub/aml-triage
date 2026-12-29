# Agent harness (headroom test, method 1)

This harness implements the "Agent" method of the frozen analysis plan
([`archive/analysis-plan.md`](archive/analysis-plan.md)). It runs one agent (Claude Haiku via headless
`claude -p` on the subscription) per alert. The agent uses only our MCP tools, and those tools
see only transactions at or before the alert's timestamp. Max 15 turns. JSON output.

| File | What it is |
| - | - |
| `src/aml_triage/agent/store.py` | Builds the label-free agent view. Past-only DuckDB queries. |
| `src/aml_triage/agent/server.py` | MCP stdio server (official `mcp` SDK 2.3, `MCPServer`) with 4 tools and an evidence ledger. |
| `src/aml_triage/agent/prompt.py` | System prompt, output JSON schema, alert description, harness hash. |
| `src/aml_triage/agent/runner.py` | Serial, resumable runner around `claude -p`. |
| `scripts/run_agent.py` | CLI wrapper for the runner. |
| `tests/test_agent_server.py`, `tests/test_agent_runner.py` | Tests. The runner tests use a fake `claude`. |

Dependency added: `mcp>=2.3.0` (`uv add mcp`).

## Data the agent can see

`build_agent_view()` writes two files next to `transactions.parquet`. Both are derived once and
rebuilt when the source is newer. On the full HI-Small data this takes 8 s at 1.4 GB peak RSS.

- `agent_tx.parquet` is the only file the server reads. Columns: `tx_id, timestamp, from_bank,
  from_account, to_bank, to_account, amount_paid, payment_currency, amount_received,
  receiving_currency, payment_format`. It has no label, typology, `edge_id` or numeric account id.
  The server refuses to start on a file that has any of those columns.
- `agent_tx_map.parquet` maps `tx_id` to `edge_id`. Only the runner reads it, to describe the
  alert and to map cited evidence back to edges.

**Why not `edge_id`?** `edge_id` is the raw CSV row index, and in HI-Small the laundering rows sit
out of place in the file:

- Within a minute, laundering rows have a mean row-order rank of 0.27, against 0.50 for normal
  rows.
- The row gap to the next transaction in time has a mean of 142k rows for laundering, against 694
  for normal rows.

So `edge_id` (and `from_id`/`to_id`, which are numbered in that same row order) would be a label
leak. The agent instead sees:

- `tx_id`: the rank by (timestamp, then the aliased transaction fields, then a keyed hash of
  `edge_id` for rows identical in every field).
- Accounts as opaque aliases `"<bank alias>:<account alias>"` (see "Account aliases" below).

### Account aliases (2026-12-29, wiring round W2)

The raw bank code and raw hex account number are numbered in generation order too, so they
leaked the label the same way `edge_id` did (analytics-tools.md found the account hex; the bank
code is worse). Since 2026-12-29 no raw id reaches an agent:

- **Shape.** `40912377:acct3f9a2b4c5d6e`: an 8-digit bank alias, `:`, `acct` + 12 hex. Raw HI-Small
  keys have a 3–7 digit bank and 9 uppercase hex (`0211050:8088DAF40`), so the two never look
  alike. The `<digits>:<alnum>` shape was kept on purpose: the gateway's account-id PII detector
  (`ACCOUNT_RE`) and memory's redaction regexes match it unchanged. An `acct-…` form with a hyphen
  would have silently switched the gateway detector off for account ids.
- **Derivation.** HMAC-SHA256 under `data/keys/account_alias.key` (32 random bytes, mode 0600,
  created on first build; `$AML_ACCOUNT_ALIAS_KEY` overrides, the test suite uses a throwaway
  key). Bank alias = HMAC(bank) mod 10^8; account alias = HMAC(bank, account), 48 bits.
  Collisions (none on HI-Small) are re-derived with a salt, in keyed order, never raw order.
  Same bank → same bank alias, so same-bank grouping survives. Stable for one key; a new key
  changes every alias (the build records the key fingerprint and rebuilds on a change).
- **Files** (`python -m aml_triage.agent.store [--force] [--registry data/raw/HI-Small_accounts.csv]`,
  18 s on HI-Small):
  - `agent_tx.parquet`: the same 11 columns, holding aliases. What every tool server reads.
  - `agent_tx_map.parquet`: `tx_id → edge_id` (runner only), as before.
  - `agent_account_map.parquet` (mode 0600): `alias, bank_alias, account_alias, bank, account`.
    **Orchestrator / analyst workspace only**; `alias_lookup()` / `unalias_lookup()` read it. No
    tool server imports these (tested).
  - `agent_entities.parquet`: `account` (alias), `owner` (keyed hash of the entity id),
    `owner_type`, for `entity_owner`. No raw registry field.
  - `agent_tx.json`: alias scheme `hmac-sha256-v1`, key fingerprint, counts.
- **Cases.** `case.json` gets `account_scheme: "hmac-sha256-v1"`; `open_case` refuses a view
  whose alert accounts are raw (a pre-aliasing view). Old case directories keep their raw ids; the
  bundle exporter refuses them unless `--legacy-raw-accounts`.
- **Raw ids reach nothing.** A raw key passed to a tool is just an unknown account
  (`found: false`).
- **The pre-aliasing view** (raw ids, old tx_ids, used by the frozen headroom runs and the old
  injection overlays) is kept at `data/processed/legacy_raw_ids/` (mode 0600). Never serve it.

**Leakage check** (`python -I -m aml_triage.analytics.alias_leakage`, offline, reads labels,
3 s, ~1.1 GB). Run on 2026-12-29 on full HI-Small (515,088 accounts, 6,357 laundering-linked,
same method as `entity_leakage`):

| Channel | AUC | AUC within activity strata | Spearman vs first CSV row |
| - | - | - | - |
| raw bank code (before) | **0.367** | **0.445** | 0.29 |
| raw account hex (before) | **0.411** | **0.414** | 0.14 |
| bank alias | 0.503 | 0.501 | −0.005 |
| account alias | 0.502 | 0.502 | −0.001 |

The within-minute `tx_id` rank had AUC 0.523 before (the raw bank code was the tie-break) and
0.497 after (5.08M transactions in shared minutes). With 6,357 positives the AUC standard error
is about 0.004, so every alias channel is within about one standard error of 0.5. Same-bank
grouping is still visible inside a case; bank *size* is structure (AUC 0.67, 0.56 within
activity), which an agent cannot count from its case-scoped, past-only view.

**Past-only.** `TxStore` defines one view, `tx = SELECT <allowlist> FROM agent_tx WHERE timestamp
<= cutoff`, and every tool queries only that view. The cutoff is the alert's own timestamp, so
other transactions in the same minute are visible (timestamps have minute resolution). Asking for
a later `tx_id` returns `found: false`, the same answer as an unknown id. `--all-data` drops the
filter and exists only for the leakage check.

## Tools (modelled on ELMI, Fu 2026; see `docs/archive/elmi-notes.md`)

All four tools are read-only, return at most 50 records ordered newest first, and include a
`truncated` flag.

- `account_summary(account)`: send and receive counts, self-transfers, distinct payees and payers,
  first and last activity, totals per currency, and counts per payment format.
- `list_transactions(account, direction=out|in|both, counterparty=None, limit<=50,
  before_tx_id=None)`: also returns `total_matching`. `before_tx_id` pages back through older
  transactions. Paging is the one addition to the spec.
- `counterparties(account, direction)`: per counterparty, the transaction count, first and last
  contact, and totals per currency. At most 50, most recent contact first.
- `get_transaction(tx_id)`.

With `--log <path>`, the server appends one JSON line per call to an **evidence ledger**:
`tool`, `args`, `returned_tx_ids`, `returned_accounts`, `truncated`, `error` and `ms`. It writes a
first line with the cutoff. On the full data each call takes about 0.2–0.3 s at about 200 MB RSS,
including a hub account with 168k transactions.

## The `claude -p` command

The runner builds this command for each (alert, run index, mode):

```
claude -p "<alert description>" --model haiku --output-format stream-json --verbose
  --json-schema '<schema>' --system-prompt-file <run_dir>/system_prompt.txt --max-turns 15
  --tools "" --strict-mcp-config --mcp-config <run_dir>/mcp.json --allowedTools "mcp__aml__*"
  --permission-mode dontAsk --no-session-persistence --setting-sources project
```

The run's environment:

- cwd is an empty temp dir.
- `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are removed.
- Parent Claude Code session variables are removed: `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`,
  `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_CODE_MESSAGING_*`, `CLAUDE_PID`
  and `CLAUDE_EFFORT`.
- `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` are set.
- `--bare` is never passed. The code asserts this.

`mcp.json` starts `python -m aml_triage.agent.server --tx agent_tx.parquet --cutoff "<alert ts>"
--log <run_dir>/tools.jsonl` with the venv's Python. In `--mode all` it passes `--all-data`
instead of `--cutoff`.

### Flags verified (2026-12-13, Claude Code 2.1.296)

I checked each flag against `claude --help`, code.claude.com/docs/en/cli-reference.md,
headless.md and env-vars.md, and the smoke run exercised all of them.

| Flag / setting | Verified | Note |
| - | - | - |
| `-p`, `--model haiku` | help + docs | `haiku` resolved to `claude-haiku-5-5` in the smoke run. |
| `--output-format json` / `stream-json` | help + docs | **Changed to `stream-json` by default** (see below). `--output-format json` is still available. |
| `--json-schema` | help + docs | The parsed output is in the `structured_output` field. The field is missing when the run ends without valid output. |
| `--system-prompt-file` | docs (not in `--help`) | Replaces the default system prompt. Accepted by 2.1.296. |
| `--max-turns` | docs (not in `--help`) | Print mode only. Accepted. The final `StructuredOutput` call counts as a turn. |
| `--tools ""` | help + docs | Disables all built-in tools. It doesn't affect MCP tools. The smoke run's tool list was `StructuredOutput` plus the 4 `mcp__aml__*` tools. |
| `--strict-mcp-config`, `--mcp-config` | help + docs | `-p` waits up to `MCP_TIMEOUT` (30 s) for the server. The smoke run showed `aml` as connected. |
| `--allowedTools "mcp__aml__*"` | help + docs | Permission rule syntax. No permission denials. |
| `--permission-mode dontAsk` | help + docs | Denies anything that would prompt. |
| `--no-session-persistence` | help + docs | Print mode only. |
| `--bare` | help + docs | **Not used.** It reads only `ANTHROPIC_API_KEY`/`apiKeyHelper` and never the claude.ai login. |
| `ANTHROPIC_API_KEY` | env-vars.md | "In non-interactive mode (`-p`), the key is always used when present", so the runner removes it. |
| `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` | env-vars.md | "Claude does not create or load auto memory files". |

**Additions to the requested command (and why):**

1. **`--setting-sources project`.** Aarmen's `~/.claude/settings.json` enables user plugins
   (superpowers, vercel, aarmen-plugins). Some of these inject context through SessionStart
   hooks. Since cwd is empty, this flag means no settings file loads at all. In the smoke run's
   `init` event, only Claude Code's two built-in plugins appeared. Auth was unaffected. Pass
   `--keep-user-settings` to turn this off.
2. **`--output-format stream-json --verbose`.** The final `result` event is the same object
   `json` returns. The stream also gives:
   - the `system/init` event, which the runner checks on every run: `apiKeySource` must be
     `"none"` (the subscription), and the tool list and plugins are recorded;
   - a `rate_limit_event` with subscription utilization;
   - the full transcript, saved per run.

   `--verbose` is required for `stream-json` in print mode.
3. **Session variables from a parent Claude Code session are removed**, so the child doesn't
   act as a nested session when the runner is launched from inside Claude Code.

## Output: `outputs/agent_runs.jsonl`

There is one line per (alert_id, run_idx, mode):

- **Ids and inputs:** `alert_id` (= `edge_id`), `tx_id`, `run_idx`, `mode` (past or all),
  `cutoff`.
- **The agent's answer:** `output`, the parsed `{decision, p_laundering, typology,
  evidence_tx_ids, rationale}`, or null. Also `has_output`, `is_error`, `subtype` and
  `stop_reason`.
- **Run stats:** `num_turns`, `duration_ms`, `duration_api_ms`, `wall_s`, `total_cost_usd` (a
  client-side list-price estimate, not a charge on the subscription), `usage`, `model_usage`,
  `permission_denials` and `api_retries`.
- **Subscription usage:** `rate_limit`, with `{status, type, utilization: {five_hour,
  seven_day}}`.
- **Tool calls:** `n_tool_calls`, `tool_calls_by_name` and `n_tool_errors`, from the ledger.
- **Evidence check:** `evidence` = `{n_cited, cited_not_retrieved, all_cited_retrieved}`.
  `cited_not_retrieved` lists cited ids that no tool returned (the alert's own `tx_id` counts as
  given). Also `evidence_edge_ids`, the cited `tx_id`s mapped to `edge_id`.
- **Audit:** `init` (model, tools, MCP server status, plugins, `apiKeySource`, version),
  `non_mcp_tools`, `harness` (hash of prompt + schema), `tool_log` and `transcript`.

Per-run files go in `outputs/agent_runs/<mode>/<alert>_r<idx>/`: `cmd.txt`, `mcp.json`,
`system_prompt.txt`, `tools.jsonl` (the ledger), `stream.jsonl` (the transcript) and
`stderr.txt`.

**How each outcome is handled:**

| Outcome | What the runner does |
| - | - |
| Clean `success` | Recorded. |
| `error_max_turns` or `error_max_structured_output_retries` | Recorded as the agent's own outcome, with `output: null`. |
| Usage or rate limit (result text or stderr, or a `rate_limit_event` with status `rejected`) | Stops the batch without recording that run and prints how to resume. |
| A recorded run with any utilization window at or above `--stop-at-utilization` (default 0.95) | Stops after recording. |
| Auth failure, or `apiKeySource` other than `none` | Stops. |
| Crash, timeout, missing result, or an `is_error` success (API error after retries) | Not recorded, so it is retried on resume. Three in a row stop the batch. |

**Resume:** re-run the same command. Any (alert, run, mode) already in the JSONL is skipped. The
run index is the outer loop, so a full pass over the sample finishes before any repeat.

## Running it (Aarmen)

```bash
cd aml-triage
# sample file: one alert id (edge_id from outputs/alerts.parquet) per line,
# or a csv/parquet/json(l) with an edge_id or alert_id column.
nice -n 10 uv run python scripts/run_agent.py --sample <sample.txt> --limit 10   # usage check
nice -n 10 uv run python scripts/run_agent.py --sample <sample.txt>              # main: 200 past
nice -n 10 uv run python scripts/run_agent.py --sample <subset50.txt> --mode all # leakage check
nice -n 10 uv run python scripts/run_agent.py --sample <subset50.txt> --runs 3   # flip check
```

- The flip check reuses run 0 from the main run, if the 50 alerts are in it, and adds runs 1–2.
- The leakage check compares its `mode=all` rows against the `mode=past` rows for the same 50
  alerts.
- Use `AML_CLAUDE_BIN=/path/to/claude` (or `--claude-bin`) to override the binary. The tests use
  this.
- The plan's usage check asks to record `/usage` before and after the first 10 runs. Each record
  also carries `rate_limit.utilization` as a cross-check.

## Smoke run (1 real call, 2026-12-13)

The smoke run used fixture alert `edge_id=62` (`tx_id 282`, a laundering ACH payment). Results
are in `outputs/smoke/`.

| Item | Value |
| - | - |
| Result | `subtype=success`, `is_error=false`, 8 turns |
| Duration | 8.6 s API, 13.1 s wall |
| Tool calls | 6 MCP calls, all logged in the ledger: get_transaction 1, account_summary 2, list_transactions 2, counterparties 1 |
| Output | `escalate`, p=0.9, scatter-gather. 4 cited ids, all retrieved by tools. |
| Model | `claude-haiku-5-5` |
| Auth | `apiKeySource: "none"`, so the subscription and no API key |
| Tools offered | `StructuredOutput` + 4 `mcp__aml__*` tools, no permission denials |
| Usage | 8 input, 6,140 cache-creation, 12,765 cache-read and 1,522 output tokens (712 of them thinking). Estimated list cost $0.0021, not billed. |
| Subscription utilization | 5-hour window 0.19, 7-day window 0.17 at the time, mostly from other sessions |

A first attempt failed at startup because of relative paths: the child runs in an empty cwd. It
made no model request. The runner now resolves all paths to absolute, and a test covers this.

## Points for Aarmen (decisions the frozen plan does not make)

1. **The detector score is not shown to the agent.** Only the transaction fields are. This keeps
   the agent's score independent of the detector's.
2. **Runs with no output** (`error_max_turns`, `has_output=false`) need a scoring rule in the
   analysis, for example "treat as escalate, p=1". The plan doesn't specify one. Decide it before
   the main run.
3. **The cutoff includes the same minute** as the alert (`timestamp <= alert timestamp`, as the
   plan says), so other transactions in that minute are visible.
4. **Typology labels map to pattern-file names** as follows: `stacked-layering` = `STACK`, and the
   others match the names (`prompt.PATTERN_TO_LABEL`).
5. **Haiku 5.5 uses extended thinking by default.** The smoke run used 712 thinking tokens. No
   effort flag is passed.
