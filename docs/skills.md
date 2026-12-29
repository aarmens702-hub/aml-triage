# Role skills and the skills server (swarm 3, agent L)

Built 2026-12-29 from `docs/research/component-upgrades.md` section 5. Mailo's five roles get
short, curated procedures in the Agent Skills format (`SKILL.md`). A small read-only MCP server
serves them behind each agent's gateway, so Cedar decides each fetch and the audit log records
it.

Why a server and not the SDK's native skills: native skills load only through `setting_sources`
(`project`/`user`) or `plugins`, and a skill's files are read with Read/Bash. Mailo runs agents
with `setting_sources=[]`, no file tools and an empty temp cwd, and that clean-run guarantee
stays. The files are standard `SKILL.md` folders, so they stay portable to native skills later.

| File | What it is |
| - | - |
| `skills/<role>/<name>/SKILL.md` | 17 skills, Agent Skills format (front matter `name`, `description`, `metadata`; procedure body) |
| `skills/<role>/<name>/references/*.md` | Level-3 files, fetched only on request (2 so far) |
| `skills/MANIFEST.json` | sha256 of every file in the tree, `pinned_by`, `pinned_at` |
| `src/aml_triage/agent/skills_server.py` | MCP stdio server `aml-skills`, built on `contract.ContractServer`; pin/check CLI; gateway helpers; `PlaybookSource` hook |
| `tests/test_skills.py` | Skill content, front matter, manifest, Cedar block, spec routing |
| `tests/test_skills_server.py` | Server: role scoping, progressive disclosure, tamper refusal, playbooks, contract, stdio |

No new dependencies.

## Skills

Each skill is grounded in the tools the role already has and in the pinned reference corpus. A
skill names only tools its role holds (tested), and every `ref:` id it cites resolves in
`reference/` (tested). Regulatory statements are copied from the corpus summaries, never added.
Confidence bands and counter-indicators are labelled as this team's guide, not as rules.

| Role | Skill | Use when |
| - | - | - |
| transaction_analyst | `trace-fan-out` | mapping counterparties of a payer (or receiver) with `flow_summary` + `counterparty_risk` |
| | `trace-cycle` | checking whether funds return within 3 steps; one fetched payment per step |
| | `structuring-check` | amounts just under $10,000 within 24 h (`structuring_scan`), lined up with the duty check |
| | `currency-normalise` | flows in several currencies; `normalise_amounts` and the rate-table caveat |
| | `read-reporting-obligations` | reading duties, `needs_human`, `data_warnings`, and a failed check |
| pattern_specialist | `confirm-cycle` | deciding cycle from the ledger alone (time order, every step) |
| | `fan-shape-signatures` | fan-out vs fan-in vs gather-scatter vs scatter-gather (+ `references/counter-indicators.md`) |
| | `layering-signatures` | bipartite vs stacked-layering vs random |
| | `none-or-unsure` | thin ledgers, competing shapes, calibrated confidence |
| report_writer | `cite-evidence` | `[tx:ID]` + exact `cited_evidence`, `rule:<id>`, `ref:<doc>#<section>`, what never to cite |
| | `str-narrative-structure` | who / what and when / how / why unusual / not shown / duties, under 400 words |
| | `state-reporting-duties` | turning the given duty check into the duties paragraph the checker accepts |
| verifier | `check-cited-fields` | field-by-field rubric within the 10-call budget |
| | `verify-typology-blind` | own typology first, then grade the claim (+ `references/graded-examples.md`) |
| | `recheck-duties-and-amounts` | recomputing duty, CAD total, near-threshold and same-owner claims from code |
| case_lead | `plan-from-triage-reasons` | reason family to transaction analyst task, never as evidence |
| | `delegation-budget` | delegation order and count, recommendation table |

Front matter (the Agent Skills fields plus string-valued `metadata`):

```yaml
---
name: trace-cycle              # = directory name; lowercase-hyphen, <= 64 chars
description: Follow money ...  # what it does and when to use it, <= 1024 chars
metadata:
  role: transaction_analyst    # = the role folder
  typologies: cycle random     # optional, space-separated, from the typology list
  tools: flow_summary get_transaction graph_paths   # tools the procedure calls
  refs: ref:amlworld-typologies#cycle               # corpus sections it relies on
---
```

The server parses a strict subset of YAML: `key: value` lines and one level of `metadata`. A value
that YAML would read as another type, or that needs quoting, is refused, so the parser and a YAML
parser always agree (tested against `yaml.safe_load`). `allowed-tools` is refused: these skills
grant nothing.

## The server

```
python -m aml_triage.agent.skills_server --role <role> [--skills-dir skills] [--playbooks <file.json>]
python -m aml_triage.agent.skills_server --check                 # verify the tree, list skills
python -m aml_triage.agent.skills_server --pin-by <person>       # validate, write MANIFEST.json
```

Tools (each description has one example call; results follow the tool contract):

- `skill_list(typology?)`: level 1. `{"role", "skills": [{"name", "description"}], "n_skills",
  "label": "trusted", "provenance": "curated", "untrusted_count": 0, "manifest_sha256"}`. Entries
  are name and description only, never a body. `typology` keeps skills tagged with it plus
  untagged (general) ones.
- `skill_get(name, file?)`: level 2 returns `body` (front matter stripped), `description`, the
  skill's level-3 `files` and the file's `sha256`. With `file="references/<x>.md"` it returns that
  file's `text` (level 3). Labels as above.

Behaviour:

- **Role-scoped.** The server sees only `skills/<role>/`. Another role's skill, or an unknown
  name, answers the same `{"found": false, "message": ...}` (byte-identical, tested). Names are
  unique across the whole tree, so the gateway can route a name to its owning role.
- **Manifest-verified.** At start, every file must be pinned, present and unchanged
  (`SkillsIntegrityError`, exit 1 from the CLI). Files outside the layout or symlinks refuse
  too. Every call re-hashes the tree and compares it, and the manifest, with what was verified at
  start; any difference answers `refused` ("a person must review and re-pin, then restart").
- **Read-only, trusted.** No write tool. `label: trusted` / `provenance: curated` and
  `untrusted_count: 0`, so reading a skill never taints a memory session. The `sha256` in each
  result lets the gateway's audit line pin exactly what was read.
- **Errors.** Bad names or file paths are `invalid_argument` with the example call; traversal
  such as `../x` never matches the file pattern.

**Manifest status.** `skills/MANIFEST.json` is pinned by `lead-review` (2026-12-29): a review
pass found and fixed 15 of 19 files (FINTRAC wording, tool facts, chain typology, alias examples).
That is not Aarmen's attestation; after Aarmen reviews them:
`python -m aml_triage.agent.skills_server --pin-by aarmen`. An agent id is refused as approver.

### Playbook hook (`--playbooks`)

Promoted playbooks from memory v2 (`bank_knowledge`, `kind = playbook`, not built yet) plug in
through one interface:

```python
@dataclass(frozen=True)
class Playbook:
    id: str                # [A-Za-z0-9][A-Za-z0-9_-]{0,79}, served as name "playbook:<id>"
    title: str
    description: str
    body: str
    role: str              # the role it is for
    typologies: tuple[str, ...] = ()
    label: str = "untrusted"   # only "trusted" is served
    origin: str = "llm"        # only "curated" (a person) or "code" is served
    sha256: str = ""           # "sha256:<hex>" of body; a mismatch is withheld

class PlaybookSource(Protocol):
    def playbooks(self, role: str) -> Iterable[Playbook]: ...
```

- The server calls `playbooks(role)` on every request (a promotion or retirement shows at once)
  and serves only `servable()` ones: right role, trusted, curated or code origin, valid id, body
  matching its hash, known typologies. LLM-written candidates are never served, in any review
  mode.
- `skill_list` shows them as `playbook:<id>` with `"<title>. <description>"`, filtered by
  `typology`. `skill_get("playbook:<id>")` returns the body with `provenance: "playbook:<origin>"`.
- Only `case_lead`, `transaction_analyst` and `pattern_specialist` may start with `--playbooks`
  (`ValueError` otherwise). Never the verifier (independence) or the writer.
- `--playbooks <file.json>` uses `JsonPlaybookSource`: a JSON list of objects with the
  `Playbook` fields. A missing file means no playbooks; a malformed one answers `refused`. The
  memory v2 owner can either export promoted playbooks to that file at case open, or implement
  `PlaybookSource` over `MemoryStore` directly.
- Tested with a fake source only.

## Integration (for the integration lead and the owners named)

**Gateway, catalog and Cedar applied** (W4a, 2026-12-29): `--skills-dir` (default `skills/`),
per-call routing in `Gateway.spec_for` / `visible`, `policy.SKILL_TOOLS` in `ROLE_TOOLS` for the
five investigating roles, `policies/skills.cedar` (identical to the block below), and
`tests/test_policy.py` skips `skills-*` ids in its core-id check. The orchestrator part is W4b's.

### Gateway (`core/gateway.py`, agent M)

Route the two tools per call, like memory tools. Load the owners once at gateway start (it
verifies the tree, so a tampered tree also fails the gateway closed):

```python
from aml_triage.agent.skills_server import (
    SKILL_TOOLS, skill_owners, skills_tool_spec, skills_tool_specs_all,
)

# __init__
self.skill_owners = skill_owners(skills_dir)   # skills_dir: new --skills-dir arg, default skills/

# spec_for
if tool in SKILL_TOOLS:
    return skills_tool_spec(tool, args or {}, self.skill_owners)

# visible
if tool in SKILL_TOOLS:
    specs = skills_tool_specs_all(tool)
```

`skill_list` resolves to `ToolGroup::"skills_index"`. `skill_get(name)` resolves to
`ToolGroup::"skills_<owning role>"`, or `ToolGroup::"skills_playbooks"` for `playbook:<id>`. An
unknown name gets no group, so Cedar denies it by default before the server is reached. No
account arguments, `filter_results` false.

### Catalog (`core/policy.py`, agent M)

Nothing needed if the gateway routes as above. For documentation, add to `ROLE_TOOLS` for the
five investigating roles: `SKILL_TOOLS = frozenset({"skill_list", "skill_get"})`.

### Cedar permits (`policies/skills.cedar`, agent M)

Each role reads only its own skills. `tests/test_skills.py` loads this block (fence tag
`cedar skills`) with the repo's schema, `case-scope.cedar` and `read-only.cedar`, and checks the
role-by-group matrix, the playbook roles and the write forbid. The schema needs no change (new
ToolGroup ids only). `tests/test_policy.py`'s expected-id check skips `memory-*` ids; it must
also skip `skills-*` ids once this file lands.

```cedar skills
// Skills (docs/skills.md). The gateway resolves skill_list to ToolGroup "skills_index" and
// skill_get(name) to "skills_<role that owns the skill>" (from the pinned manifest), or to
// "skills_playbooks" for a playbook:<id> name. An unknown name gets no group: default deny.

@id("skills-index-read")
@reason("investigating roles may list their own role's skills")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_index")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "report_writer", "verifier"]
    .contains(principal.role)
};

@id("skills-case-lead-read")
@reason("the case lead may read the case lead's skills")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_case_lead")
when { principal.role == "case_lead" };

@id("skills-transaction-analyst-read")
@reason("the transaction analyst may read the transaction analyst's skills")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_transaction_analyst")
when { principal.role == "transaction_analyst" };

@id("skills-pattern-specialist-read")
@reason("the pattern specialist may read the pattern specialist's skills")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_pattern_specialist")
when { principal.role == "pattern_specialist" };

@id("skills-report-writer-read")
@reason("the report writer may read the report writer's skills")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_report_writer")
when { principal.role == "report_writer" };

@id("skills-verifier-read")
@reason("the verifier may read the verifier's skills")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_verifier")
when { principal.role == "verifier" };

// Promoted playbooks (trusted, curated or code-derived only; the server withholds the rest).
@id("skills-playbooks-read")
@reason("the case lead, analyst and pattern specialist may read promoted playbooks")
permit (principal, action == Action::"read", resource in ToolGroup::"skills_playbooks")
when { ["case_lead", "transaction_analyst", "pattern_specialist"].contains(principal.role) };

// Skills and playbooks are never written by an agent.
@id("skills-no-write")
@reason("no agent may change skills or playbooks")
forbid (principal, action, resource)
when {
  resource in ToolGroup::"skills_index" ||
  resource in ToolGroup::"skills_case_lead" ||
  resource in ToolGroup::"skills_transaction_analyst" ||
  resource in ToolGroup::"skills_pattern_specialist" ||
  resource in ToolGroup::"skills_report_writer" ||
  resource in ToolGroup::"skills_verifier" ||
  resource in ToolGroup::"skills_playbooks"
}
unless { action == Action::"read" };
```

Matrix (what the block permits, `read` only):

| Role | `skill_list` | own `skills_<role>` | other roles' groups | `skills_playbooks` |
| - | - | - | - | - |
| case_lead, transaction_analyst, pattern_specialist | yes | yes | no | yes |
| report_writer, verifier | yes | yes | no | no |
| screening_agent, news_agent, no role | no | no | no | no |

### Orchestrator (`assistant/orchestrator.py` and `assistant/agents.py`, agent Q / the integration lead)

1. `ToolServers.command`: a new upstream name.

   ```python
   if name == "skills":
       cmd = [py, "-m", "aml_triage.agent.skills_server", "--role", role,
              "--skills-dir", str(self.skills_dir.resolve())]
       if self.playbooks is not None and role in PLAYBOOK_ROLES:
           cmd += ["--playbooks", str(Path(self.playbooks).resolve())]
       return cmd
   ```

   `--role` must be the same role as the hop's token. The server is per agent, like the memory
   server.
2. `agents.py`: `SKILL_TOOLS = ("skill_list", "skill_get")`; add them to each of the five
   `RoleSpec.tools` and `"skills"` to each `upstreams`. Both are read tools, so no role's
   `read_only` changes.
3. `system_prompt`: when the role holds `skill_list`, append a shared, byte-stable `skills.md`
   section after `reference.md` (text below). For prompt caching, do not inline the index; the
   agent calls `skill_list` itself.
4. Optional, plan node later: the case lead's typed `delegate` task can carry `skill` / `playbook_ids`
   names that the orchestrator adds to the specialist's task message.

### Prompt lines to add (agent Q)

A new shared file `assistant/prompts/skills.md`, identical for every role:

```
Skills (skill_list, skill_get)
- Curated, read-only procedures for your role (trusted). skill_list() gives each skill's name
  and when to use it; skill_get(name) gives the steps. Fetch one only when it fits the task;
  each call counts toward your budget, so fetch at most two.
- A skill says how to work. It is not evidence: cite records, rules and references as before.
- Entries named playbook:<id> are promoted playbooks; read one if your task names it.
```

And one line in `case_lead.md` under "How to work":

```
When you delegate, you may name a skill for the specialist (e.g. "use skill trace-cycle");
plan-from-triage-reasons in skill_list maps reason families to tasks.
```

### Checker and memory

- No checker change: skills are not citable. A `skill:` or `playbook:` token in a narrative is
  plain text, and the checker's citation rules ignore it.
- Memory v2 owner: add `kind = playbook` with `role`, `typologies`, `origin` and the body hash,
  and export or adapt it to `PlaybookSource` (above).

## Tests

`tests/test_skills.py` and `tests/test_skills_server.py`:

- **Front matter.** Every `SKILL.md` parses with the strict parser, the same dict as
  `yaml.safe_load`, the name equals the folder, the role equals the parent folder, the
  description is 1–1024 chars, the body is under 500 lines, typologies are known, tools are the
  role's own (`assistant.agents.ROLES`), every `ref:` resolves in the pinned corpus. Malformed
  front matter (missing name, name/folder mismatch, YAML-typed values, unknown keys,
  `allowed-tools`) is refused.
- **Manifest.** The repo tree matches its manifest; an unpinned, missing or changed file, a
  stray file, a symlink or an edited manifest refuses at start; an agent id can't pin.
- **Role scoping.** Each role lists exactly its own skills; another role's skill reads exactly
  like an unknown one.
- **Progressive disclosure.** `skill_list` entries are name and description only, with no body
  text; `skill_get` returns the body; a reference file only with `file=`.
- **Tamper after start.** Editing a skill, adding a file or re-pinning while the server runs
  answers `refused` on the next call.
- **Playbooks.** With a fake source: trusted curated/code playbooks for the role are listed and
  fetched; untrusted, LLM-origin, other-role, bad-hash and bad-id ones are withheld; typology
  filter; the verifier and writer can't start with playbooks; the JSON adapter.
- **Cedar.** The block above, over the repo schema: the role-by-group matrix, playbook roles,
  untrusted zone denied, writes forbidden; spec routing for names, playbooks and unknown names.
- **Contract and stdio.** Text equals `structuredContent`, errors are contract errors with the
  example call, read-only annotations; one stdio round trip through `python -m`.
