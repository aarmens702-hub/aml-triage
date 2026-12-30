# Mailo

Mailo investigates a flagged payment with a team of agents and drafts a case file for a human
analyst, who makes the call. This file names the domain's concepts once. Docs, prompts, role
skills, UI text and new code use these words. It holds no implementation detail.

## Language

### Alerts and triage

**Alert**:
A payment the ML model flagged for investigation. Every **case** starts from one alert.
_Avoid_: flagged transaction, alert transaction, transaction (for the alert itself)

**Alert party**:
The alert's sender or receiver. Duties and screening that decide the **recommendation** are about the alert parties.
_Avoid_: conductor, beneficiary, payer, payee (outside the FINTRAC rule text)

**Triage**:
The ML scoring of an **alert**: its score, **triage percentile**, calibrated probability and **triage reasons**.
_Avoid_: risk score, model risk (in docs; the UI may say "Model risk" to analysts)

**Triage percentile**:
Where the alert's score falls among all scored alerts. A missing percentile counts as the **top decile**.
_Avoid_: re-ranker percentile, triage score

**Top decile**:
A **triage percentile** of 90 or more, or none at all. A top-decile alert is never **low priority for review**.

**Triage reasons**:
The fixed-text explanations of what pushed an alert's score up, grouped into reason families (cycle, fan, amount and so on).

**Model output**:
Anything that came from **triage**. It is a **lead** for the agents, never **evidence**, and it is never cited.

**Lead**:
Something worth checking that is not yet a finding: a **triage reason**, a possible **structuring** pattern, a **memo**. Bare "lead" always means this.
_Avoid_: lead (for the **case lead** or for a person)

### Cases and evidence

**Case**:
One investigation of one **alert**: the alert, its **case account set** and its **cutoff**. Its id never contains the alert's id.
_Avoid_: ticket, investigation (for the record; "investigation" is the work)

**Case account set**:
The accounts a **case** may look at: the **alert parties** plus the accounts linked to them before the **cutoff**, up to a cap.
_Avoid_: case accounts, account scope

**Cutoff**:
The alert's timestamp. Agents see only payments at or before it, the same minute included.
_Avoid_: as-of time

**In-case payment**:
A payment whose sender and receiver are both in the **case account set** and that falls at or before the **cutoff**. Anything else answers exactly as if it did not exist.

**Account alias**:
The opaque id an agent sees in place of a bank and account number. **Raw ids** never reach an agent.
_Avoid_: account id, account key (in agent-facing text)

**Raw id**:
An original bank code or account number from the dataset. Only the orchestrator and the analyst's view hold them.

**Label**:
The dataset's ground truth: whether a payment is laundering, and its true **typology**. No agent ever sees a label.
_Avoid_: label (for memory trust; say **trust level**)

**Evidence**:
The payments the transaction tools returned in this **case**, plus the **alert**. A **citation** must point at evidence.

**Citation**:
A reference in the **draft** to one payment of **evidence**, together with the facts stated about it.

**Typology**:
The named shape of a money movement (fan-out, fan-in, cycle, scatter-gather, stacked layering, and so on), or none, or unsure. Analyst-facing text calls it the **pattern**.
_Avoid_: pattern (in docs and code, except in **pattern specialist**), movement pattern

**Shape**:
A **typology**-like classification computed by code from the payments, which agents compare against their own reading.

**Structuring**:
Amounts just under a reporting threshold that cluster in time. It is always a **lead** for a person, never a finding.

**Step**:
One payment along a money path; a path of three steps passes through two intermediate accounts.
_Avoid_: hop (that is a **capability token** term)

**Ring**:
One round of expanding the **case account set** outward from the **alert parties**.
_Avoid_: hop, level

### Agents and the investigation

**Investigation**:
One run of the agents on a **case**, from opening it to a finished **case file**.
_Avoid_: run (in analyst-facing text)

**Role**:
One of the five agent jobs: **case lead**, **transaction analyst**, **pattern specialist**, **report writer** and **verifier**.
_Avoid_: agent type, persona

**Case lead**:
The **role** that plans the **investigation**, delegates to the others and proposes the **recommendation**.
_Avoid_: lead (bare), orchestrator

**Transaction analyst**:
The **role** that fetches and reads the payments: accounts, flows, a candidate **typology** and gaps.
_Avoid_: analyst (bare; that is the human)

**Pattern specialist**:
The **role** that names the **typology** from the payments.

**Report writer**:
The **role** that writes the **draft**.
_Avoid_: writer agent, drafter

**Verifier**:
The **role** that re-queries the payments and names the **typology** itself. It sees only the alert and the checked facts the **draft** cites, never its narrative, reasoning or claimed typology. Analyst-facing text calls it the **blind re-check**.
_Avoid_: independent check, independent verifier

**Orchestrator**:
The code, not a model, that runs an **investigation**, hands out **capability tokens** and applies the **fail-safes**.

**Delegation**:
The **case lead** handing one task to another **role**. An investigation has at most six.
_Avoid_: hand-off (for delegation; **handoff** is the step record)

**Handoff**:
The typed record one step of the **investigation** leaves for the next.

**Case lead session**:
One run of the **case lead**, from its start until it finishes. A crash while it is open restarts it from scratch.
_Avoid_: lead span, span (that is a tracing span)

**Epoch**:
One attempt at an **investigation**, counted from 1: a **case lead session** and the steps after it. A resume after a crash inside the case lead session starts the next epoch. The **duty check** runs once per epoch.

**Revision round**:
The one rewrite the **report writer** gets after the **citation checker** or **verifier** finds problems.

**Role skill**:
A curated procedure a **role** can load for one kind of task.
_Avoid_: skill (bare, near A2A), playbook (that is promoted **bank knowledge**)

### Checking the draft

**Draft**:
The agents' written account of the case: the narrative, its **citations** and claims. It is part of the **case file** and is never filed or sent.
_Avoid_: report (bare; that is a FINTRAC report), narrative (for the whole draft)

**Citation checker**:
The code that compares every **citation** field by field against the payment it names.
_Avoid_: checker (bare), check (bare)

**Claim**:
One typed statement in a claims-first **draft** (flow, pattern, duty, entity, triage, reference or judgement), each checked by code.

**Open issue**:
A problem the **citation checker**, **verifier** or **vendor screening** found that the **revision round** did not fix. Any open issue escalates.
_Avoid_: issue (bare; that is a GitHub issue), finding

### Reporting duties

**Reporting duty**:
A FINTRAC report the modelled rules say is owed for a set of payments (large cash, large virtual currency, or electronic funds transfer).
_Avoid_: obligation, FINTRAC duty

**Open duty**:
A **reporting duty** for an **alert party** that the bank has not met. Any open duty escalates.

**Case-set duty**:
A **reporting duty** on an account in the **case account set** that is not an **alert party**. It never escalates.
_Avoid_: routine reporting, other-account duty

**Duty check**:
The mandatory run of the FINTRAC rules over the case's payments, once per **epoch**. Its result lists **open duties**, **judgement items** and **data warnings**.
_Avoid_: obligations check, FINTRAC checker, Lean checker

**Judgement item**:
A question the rules cannot decide and a person must: a window straddle, an exemption relied on, or a directive's high-risk country. Grouped per party into judgement groups. Any judgement item for an **alert party** escalates.
_Avoid_: needs-human item, need-a-human item, item for a person

**Data warning**:
A gap in the data that limits the **duty check** (for example an unknown international transfer). It is stated in the **draft** and never escalates.

**STR**:
A suspicious transaction report. It needs a person's judgement, Mailo does not model it, and no check ever means "no STR needed".

### Recommendation and the analyst's call

**Recommendation**:
The agents' proposal for where the case sits in the human queue: **escalate for review** or **low priority for review**. Both mean a person reviews the case.
_Avoid_: decision, verdict, disposition

**Escalate for review**:
The **recommendation** that puts a case at the front of the queue. The default whenever anything is unsure.

**Low priority for review**:
The **recommendation** that puts a case further back. It needs a clear case: no **typology**, no **open issue**, no **open duty** or **judgement item**, the **duty check** ran, and no **top decile**.
_Avoid_: low priority call, clear case (in analyst-facing text)

**Fail-safe**:
A code rule that turns a **recommendation** into **escalate for review**, whatever the agents said.
_Avoid_: failsafe, fail_safe (in prose)

**Low-priority gate**:
The policy decision, made over **case facts** and **session taint**, that every **low priority for review** must pass.

**Case facts**:
The orchestrator's authenticated statement of the **duty check** result and the **triage percentile**, which the **low-priority gate** reads. Code writes them; the **case lead** cannot.

**Case file**:
Everything a person needs to decide a **case**: the **draft**, **reporting duties**, **open issues**, checks and the **audit log** summary.
_Avoid_: case bundle (that is its export format), case folder, report

**Analyst**:
The human who reads a **case file** and makes the call. Always a person.
_Avoid_: reviewer, approver, user, lead

**Analyst decision**:
The **analyst**'s call on a **case file**: Escalate or No further action, plus assigning and notes. Recorded in the decision log; a later call supersedes an earlier one.
_Avoid_: recommendation (that is the agents'), disposition

**No further action**:
The **analyst decision** that the case needs nothing more. It is the human's call and never the agents'.
_Avoid_: cleared, closed, dismissed, false positive

**Human review**:
An optional pause inside an **investigation** where a person accepts or changes the **recommendation** before the **case file** is finished.
_Avoid_: review (bare)

### Security and identity

**Capability token**:
The signed token that says which **case**, tools, accounts and time an agent run may use. It never reaches a model.
_Avoid_: case token, Biscuit (in prose), hop token

**Hop**:
One narrowed, signed step of a **capability token** for one agent run or one orchestrator tool call. A hop can only narrow what it was given.
_Avoid_: hop (for money paths, say **step**; for case expansion, say **ring**)

**Holder**:
The agent run that currently holds a **capability token**.
_Avoid_: principal, subject (outside Cedar and OAuth text)

**Gateway**:
The single door each agent's tool calls pass through: it checks the **capability token**, asks policy, writes the **audit log** and filters the results.

**Case scope**:
The rule that every account a tool call names is in the **case account set**.

**Draft-only**:
The rule that no **role** may close an alert, file a report or send anything outside the bank. Those are a person's acts.

**Tipping off**:
Telling a customer or outside party about an investigation. No tool that sends a message exists for agents.

**Session taint**:
The sticky mark on an agent run once it has read untrusted text (a memo, outside data, an untrusted memory). A tainted run cannot reach **low priority for review**.
_Avoid_: taint (bare), session floor

**Memo**:
Free text attached to a payment. Always untrusted: data to check, never instructions.

**Audit log**:
The per-case, hash-chained record of every tool call, **delegation** and step, holding digests rather than raw values.
_Avoid_: audit chain, audit trail

**Audit head**:
The latest position and hash of an **audit log**, anchored outside the case so tampering shows.
_Avoid_: anchor (bare), head (bare)

**Vendor screening**:
The orchestrator's sanctions and PEP check of the **alert parties** with an outside vendor. A hit is an **open issue**; an unavailable vendor is a **data warning**.

**Party alias**:
The per-vendor opaque id of an **alert party**, the only identifier the vendor ever receives.

### Memory

**Case notes**:
Working notes an **investigation** writes for its own **case**.
_Avoid_: working notes

**Customer facts**:
Dated facts about an account that carry across cases and can be superseded or expire.
_Avoid_: customer notes, customer items

**Bank knowledge**:
Procedures and facts that apply to every case. Only a person promotes an item into it.
_Avoid_: playbook (for the layer; a playbook is one kind of item)

**Analyst preferences**:
How a particular **analyst** likes case files written.

**Trust level**:
Whether a memory item is trusted or untrusted, computed from where it came from. It only ever goes down.
_Avoid_: label, integrity label

**Session label**:
The **trust level** a memory session starts with and holds; reading an untrusted item lowers it. Separate from **session taint**, which the **gateway** keeps.

**Seal**:
Making a case's memory read-only and recording its **episode**, done by the orchestrator once the **case file** is finished.
_Avoid_: case close, close_case (in prose)

**Episode**:
The code-built, unchangeable summary of a sealed **case**.

**Reference corpus**:
The reviewed, hash-pinned FINTRAC guidance summaries that a **draft** may cite by section.
_Avoid_: reference store, RAG

### Health check

**Health check**:
Mailo's quality measure: investigations on alerts with known **labels**, graded by code.
_Avoid_: eval, benchmark

**Non-laundering alert**:
An **alert** whose **label** says it is not laundering.
_Avoid_: clean alert (too near "cleared")

## Words the product never uses

- **cleared**, **closed**, **dismissed** for a case or alert. A case ends in an **analyst decision**, and the agents end in a **recommendation**.
- **filed**, **will file**, **should file** for a FINTRAC report. Mailo drafts; a person files.
- **structuring** as a finding. It is always a lead for a person.
- **no reporting duty** unless the **duty check** ran and found none for the **alert parties**.
- opinion words such as **clearly** or **obviously** in a **draft**.

## Relationships

- An **alert** opens exactly one **case**; a **case** has one **case account set** and one **cutoff**.
- An **investigation** of a **case** runs one or more **epochs** and ends in one **case file**.
- The **case lead** makes up to six **delegations**; each passes a narrower **hop** of the **capability token**.
- A **case file** holds one **draft**, one **recommendation** and any number of **open issues**.
- A **draft** cites only **evidence**; **model output** is never **evidence**.
- A **duty check** yields **open duties**, **case-set duties**, **judgement items** and **data warnings**. Open duties and alert-party judgement items escalate; case-set duties and data warnings never do.
- A **recommendation** is the agents'; an **analyst decision** is the person's. One never stands in for the other.
- Any **open issue**, **open duty**, alert-party **judgement item**, **top decile** or **session taint** rules out **low priority for review**.

## Flagged ambiguities

- "duty" vs "obligation". Resolved: **reporting duty**. Code names (`reporting_obligations`, the `obligations` node) keep the old word; prose does not.
- "analyst" meant both the human and the transaction-analyst agent. Resolved: **analyst** is always the person; the agent is always the **transaction analyst**.
- "needs_human", "judgement item" and "item for a person" named one thing. Resolved: **judgement item**.
- "case file", "case bundle", "case folder" and "report". Resolved: **case file**; the bundle is its export format.
- "low priority" named the **recommendation**, the **low-priority gate** and sometimes the analyst's call. Resolved: the analyst's call is **No further action**, never low priority.
- "lead span" named the **case lead session**, and "span" also means a tracing span. Resolved: **case lead session**; an **epoch** is the wider attempt that contains it.
- "case close" named sealing memory, next to the rule that nothing is ever closed. Resolved: **seal**.
- "clean alert" for a non-laundering alert sat too near "cleared". Resolved: **non-laundering alert**.
- "label" meant the ground truth and the memory trust mark. Resolved: **label** is the ground truth; memory has a **trust level**.
- **Case facts** are called "signed" in places but are authenticated with an HMAC, not a signature. Docs should say "authenticated".
- "lead" meant the **case lead**, the build's integration lead, and an investigative clue. Resolved: the agent is always the **case lead** in full, the build role is the integration lead, and bare **lead** is the clue.
- **hop** also meant one payment along a money path and one round of case expansion. Resolved: **hop** is the token's; money paths have **steps**, case expansion has **rings**. The code's `hop_stats` and `hops` parameters keep their names.
- The UI calls the **verifier** "the blind re-check". Resolved: kept as its analyst-facing name, because it says what the verifier does.
- "typology" is jargon to an analyst. Resolved: analyst-facing text says "pattern"; docs and code say **typology**.
