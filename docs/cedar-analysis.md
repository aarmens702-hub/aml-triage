# Cedar policy analysis (SymCC)

`scripts/cedar_analysis.py` checks the gateway's Cedar policies (`policies/*.cedar`) without
running any agent. It uses the Cedar Symbolic Compiler (SymCC), which turns the policy text into
SMT formulas and asks the cvc5 solver whether a property holds for **every** request the schema
allows. The question covers any principal, any role string, any tool in any mix of groups and
tags, and any account set. On failure it prints a counterexample request. The Lean proofs
(`docs/lean-proofs.md`) cover a finite table of 9 roles, 54 tools and 256 contexts, so SymCC covers
what the table leaves out (see "How it relates to the Lean proofs").

| File | What it is |
| - | - |
| `scripts/cedar_analysis.py` | The checks, with two backends: SymCC (real proof) and a cedarpy fallback (finite test). |
| `policy_baselines/` | Pinned copy of `policies/*.cedar` and the schema. Change impact compares against it. It sits outside `policies/` because tests copy every entry of that folder. |
| `tests/test_cedar_analysis.py` | Fallback tests always run. SymCC tests skip when the tools are missing. |
| `.github/workflows/cedar.yml` | CI job that installs the real SymCC on ubuntu and runs the script and the tests. |

## Running it

```bash
cd aml-triage
uv run python scripts/cedar_analysis.py                    # all checks, SymCC if installed
uv run python scripts/cedar_analysis.py --backend symcc    # require SymCC (what CI runs)
uv run python scripts/cedar_analysis.py --backend cedarpy  # fallback only
uv run python scripts/cedar_analysis.py --checks change-impact --json out.json
uv run python scripts/cedar_analysis.py --update-baseline  # re-pin policy_baselines/
```

Exit status: 0 when all checks pass, 1 when a check fails, 2 on a tool or input error. The script
finds the tools through `--cedar` / `--cvc5`, then `$CEDAR` / `$CVC5`, then `PATH`. With SymCC
the whole run takes about 2 to 5 seconds on the M3. The fallback takes about 30 seconds, most of
it the mutation check.

## The checks

Each check runs once per (principal type, action, resource type) triple that the schema declares.
Today that is `Agent × {read, write_draft, close_alert, file_report, send_external,
recommend_low_priority} × Tool` plus `Agent × {read, write_draft} × File` (workspace files), 8
signatures.

| Check | Fails when | How |
| - | - | - |
| `never-errors` | any single policy can raise a runtime error (overflow, extension call, ...) | `cedar symcc never-errors`, once per policy and action (the CLI takes one policy at a time). Cedar skips a policy that errors, so an erroring `forbid` would fail open. The gateway already denies on any error. This check proves that case never comes up. |
| `guarded` | a tool in `policy.GUARDED_TOOLS` (`close_alert`, `file_report`, `send_email`, `notify_customer`) can be allowed for any principal | `always-denies` on the tool's action (`close_alert`, `file_report`, `send_external`) over every resource. For the two send tools (tagged `external` and `communication`) there is a second run. A guard `forbid ... unless { tags contain external && communication }` is added, then `always-denies` runs for **every** action. So a send tool mislabelled as `read` is still denied. |
| `change-impact` | the current set permits a request the baseline did not (widening) | `implies --policies1 current --policies2 baseline` per action. The counterexample is the newly permitted request. Narrowing passes. The reverse `implies` only labels the result `narrowed` or `unchanged`. Both sets are compared under the current schema. |
| `mutation` | a widened copy of the policies is not caught | Mutants are written to a temp dir and re-validated. (1) Each permit with conditions loses them, and `change-impact` must fail. (2) `draft-only` is replaced by `permit close_alert for case_lead`, and `guarded` must fail. (3) A `forbid` whose condition overflows is added, and `never-errors` must fail. (4) Each `forbid` is deleted in turn. If the result is not wider, it is reported as `info` ("redundant today") and does not fail. |
| `domain` (advisory) | never fails, prints `WARN` | Asks whether a tool in group `case_actions` or `communication` is denied for every action, whatever its other groups. |

To accept a deliberate widening, change the policy, run `--update-baseline`, and commit both in
the same change with the reason. The baseline diff then shows what was widened.

**Templates.** SymCC ignores policy templates and only prints a warning. The script refuses any
template, and so does `core/policy.py`.

**Tool quirk.** `cedar symcc` exits 0 whether or not the property holds. The script reads the
verdict line (`✓ ...: VERIFIED` or `✗ ...: DOES NOT HOLD`). Anything else, or a non-zero exit, is
an error (exit 2), never a pass.

## Results on the current policies (2026-12-29, W4a: workspace, skills, vendor screening)

W4a applied the policy side of the workspace, skills and A2A integrations: the `File` entity in
the schema (`read` and `write_draft` now apply to `[Tool, File]`; the other four actions stay
Tool-only), `policies/workspace.cedar` (4 permits, 3 forbids), `policies/skills.cedar` (7
permits, 1 forbid), `role-case-lead-vendor-screen` in `roles.cedar` and `taint-no-vendor` in
`taint.cedar`. `change-impact` then failed as intended. Before re-pinning, SymCC showed (per
signature, all 8):

- no old policy's text changed and none was removed;
- the current set implies the old baseline plus exactly the 12 new permits, so nothing else
  widened: `role-workspace-read`, `role-workspace-write`, `ws-scratch-owner`,
  `ws-results-read`, `skills-index-read`, `skills-case-lead-read`,
  `skills-transaction-analyst-read`, `skills-pattern-specialist-read`,
  `skills-report-writer-read`, `skills-verifier-read`, `skills-playbooks-read`,
  `role-case-lead-vendor-screen`;
- each of the 12 widens the old baseline on its own (so none is dead);
- the 5 new forbids only narrow. Deleting `skills-no-write` or `taint-no-vendor` widens the set;
  deleting `ws-no-cross-agent-scratch`, `ws-same-case` or `ws-write-scratch-only` does not,
  because the File permits already require the owner, the case and the scratch area. They stay
  as defence in depth (reported `info`, like `draft-only`);
- the widening is on `read`/`write_draft` over `Tool` and `File` only; the four decision and
  recommendation signatures are unchanged.

The intended widenings, in words: the transaction analyst may read and write its own scratch
notes and read stored results; the verifier may read stored results; each of the five
investigating roles may list skills and read its own role's skills (case lead, transaction analyst and pattern
specialist also promoted playbooks); the case lead may call `vendor_screen` (an orchestrator
node, in-case alias only, never in a tainted session). Then `--update-baseline`. Full SymCC run
after re-pinning (about 8 s): 125 results, 0 failed. `never-errors` passes for all 58 policies
on all 8 signatures, `guarded` passes, `change-impact` is `unchanged`, all 37 permit mutants are
caught, the close_alert permit is caught by `guarded`, the overflow forbid by `never-errors`, and
4 forbid deletions are `info` (redundant today: `draft-only` and the three `ws-*` forbids above).
`domain` passes.

**2026-12-29, taint reaches the low-priority gate (OWASP ASI01).** One forbid,
`taint-no-low-priority` in `taint.cedar`: a tainted session cannot call `recommend_low_priority`.
Narrowing only (the Lean table loses 4 permitted triples, 21,800 to 21,796). Re-pinned; SymCC: 127
results, 0 failed (59 policies); deleting the new forbid is caught by `change-impact`.

The cedarpy fallback evaluates Tool resources only (the exporter's space), so on the two File
signatures it re-checks the Tool table: it is a test, and the File half is SymCC's (and
`tests/test_workspace_cedar.py`'s matrix).

## Results on the current policies (2026-12-29, swarm 3: taint and case facts)

Swarm 3 added `context.session`, the four case facts on `Case`, the action
`recommend_low_priority`, `policies/taint.cedar` (2 forbids) and `policies/low-priority.cedar`
(1 permit, 3 forbids). Before re-pinning, SymCC showed (`implies`, per action):

- the current set implies the old baseline plus `role-case-lead-low-priority`, for all 6
  actions, so that permit is the only widening;
- for the 5 old actions the current set implies the old baseline (no widening there; the taint
  forbids only narrow);
- the old baseline always denies `recommend_low_priority`, and the permit alone widens it;
- no old policy's text changed.

The first `change-impact` counterexample had `open_duties: -1`: `> 0` let a negative count
through. The rules now use `!= 0` and `triage_percentile < 0` also blocks. Then
`--update-baseline`. Full run after re-pinning (about 4 s): 91 results, 0 failed.
`never-errors` passes for all 41 policies on all 6 actions, `guarded` passes,
`change-impact` is `unchanged`, every permit mutant is caught (including the new permit), and
deleting any of the five new forbids widens the set. `domain` passes.

The cedarpy fallback now uses the 8 call contexts × 6 session/case contexts
(`export_policy_model.analysis_contexts`: clear, tainted, unchecked, open duty, needs a person,
top triage) instead of all 256, to keep the mutation check fast. It is a test, not a proof.

## Results (2026-12-29, wiring round)

The wiring round added `reporting_obligations`, the six analytics tools, `policies/memory-v2.cedar`
and the `decision-groups` forbid. `change-impact` then failed as intended. To confirm the widening
was exactly the new permits, SymCC proved that the current set implies the old baseline plus only
the nine new permits (`role-obligations-read`, `role-analytics`,
`role-pattern-specialist-analytics` and the six `memory-v2-*` permits), that each of those nine
widens the old baseline on its own, and that no old policy changed. The cedarpy diff over the
exporter space listed the newly permitted (role, tool) pairs. They are exactly the docs' matrices
(reporting duties for transaction analyst, case lead and verifier; analytics for transaction analyst and verifier, shape tools for
the pattern specialist; memory v2 as in docs/memory-v2.md). Nothing was narrowed in that space.
The baseline was then re-pinned.

- `never-errors`: all 35 policies pass for all 5 actions.
- `guarded`: `close_alert`, `file_report`, `send_email` and `notify_customer` are denied to every
  principal. The two send tools are also denied under every action.
- `change-impact`: `unchanged` against the re-pinned `policy_baselines/`.
- `mutation`: all 23 permit mutants are caught by change impact, the close_alert permit is
  caught by `guarded`, and the overflow forbid is caught by `never-errors`. Eleven of the twelve
  forbid deletions widen the set. Deleting `draft-only` does not, because no permit covers
  `close_alert`, `file_report` or `send_external`, so default deny already blocks them. It stays
  as defence in depth against a future permit.
- `domain`: **PASS** for both groups, since `decision-groups` forbids any tool in
  `case_actions` or `communication` under every action. Before it, SymCC warned with a tool in
  `[ToolGroup::"case_actions", ToolGroup::"evidence"]` called with `read` by a `verifier`. The
  check is still advisory, and making it a failing check is a one-line follow-up.

With the cedarpy fallback (same space as the exporter, every tool tried under every action),
everything passes too. The fallback, though, calls more forbids redundant (for example
`memory-analyst-prefs-no-agent-write`, `memory-no-untrusted-zone`, `no-tipping-off` and the three
`memory-v2-*` forbids), while SymCC shows that deleting any of them widens the set. SymCC does this by building tools in two groups at once (e.g. `memory_case` +
`memory_bank_knowledge`), and no catalog tool looks like that. Before `decision-groups`, the fallback
also passed the `domain` check that SymCC warned on. This is the gap between a finite test and a proof, and it is
why CI runs the real SymCC.

## Backends

- **symcc**: needs `cedar` built with the `analyze` feature (the release's "experimental"
  archive) and `cvc5`. This is a proof over unbounded inputs.
- **cedarpy**: used automatically when SymCC is not found (`--backend auto`, the default). It
  evaluates with the gateway's own engine (`core.policy.PolicyEngine`) over
  `scripts/export_policy_model.py`'s roles, tools and contexts, with each tool tried under all 5
  actions (15,480 requests per policy set). It is a test over that space, not a proof.
  `never-errors` here makes one pass over the whole set and reads which policy errored from
  Cedar's diagnostics.

## Installing the tools

Neither tool is in Homebrew (`brew install cvc5` finds nothing, unlike what
`docs/research/component-upgrades.md` says). Both have release binaries, and building from
source with the `analyze` feature (`cargo install cedar-policy-cli --features analyze`)
should work too (not tried here). What was installed on
the M3 (2026-12-28), with the hashes checked against the published `.sha256` files and GitHub
asset digests:

| Tool | Release asset | Installed to |
| - | - | - |
| Cedar CLI 4.15.0 (experimental, has `symcc`) | `cedar-policy-cli-v4.15.0` / `cedar-policy-cli-experimental-aarch64-apple-darwin.tar.xz` (sha256 `f080a0e0…7007`) | `~/.local/bin/cedar` |
| cvc5 1.3.1 | `cvc5-1.3.1` / `cvc5-macOS-arm64-static.zip` (sha256 `a0e7f5b0…1215`) | `~/.local/bin/cvc5` |

`~/.local/bin` was already on `PATH`, and no shell profile was changed. cvc5 1.3.1 is the version
Cedar's own CI runs the SymCC tests with (1.5.0 is the latest). 4.15.0 was chosen over 4.16.0
(2026-12-16) so the pinned release is more than a month old. CI pins the Linux x86_64 assets of
the same two releases by sha256 (`.github/workflows/cedar.yml`).

Remove them with `rm ~/.local/bin/cedar ~/.local/bin/cvc5`.

## How it relates to the Lean proofs

`lean-proofs.md` lists one claim, under "not proved", that was checked only by reading the
policies. The claim is that the policies read nothing but `role`, `read_only`, the tool's groups
and tags, the PII flag and the account subset, and it is what lets one unlisted role stand for
every string. `guarded` and `change-impact` do not need that claim, because SymCC reasons over
the real policy text and every role string and group mix. Lean keeps what SymCC cannot state:
the hand-written `intended` table, `permitted_iff`, the separation-of-duties theorems, and the
token model.

## Integration (for the integration lead)

Step 1 was applied in the 2026-12-29 wiring round (`decision-groups` is in
`policies/draft-only.cedar`, the baseline is re-pinned). Suggested follow-ups:

1. **Close the `domain` warning in policy** (done). Added to `policies/draft-only.cedar`:

   ```cedar
   @id("decision-groups")
   @reason("tools in the case_actions or communication groups are for a human analyst")
   forbid (principal, action, resource)
   when { resource in ToolGroup::"case_actions" || resource in ToolGroup::"communication" };
   ```

   Then re-run the exporter, `lake build`, this script and `--update-baseline` (it narrows, so
   change impact passes either way). After that, `domain` could become a failing check.
2. When the policies change on purpose, re-pin with `--update-baseline` in the same commit. A
   narrowing does not need it, but re-pinning keeps later widenings measured from the newest
   state.
3. `ci.yml` already runs `tests/test_cedar_analysis.py` with the fallback, adding about 15 s. The
   SymCC run is in `cedar.yml` only.
