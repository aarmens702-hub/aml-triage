/-
  Access-control properties of the Cedar policy table (Generated.lean), checked by Lean.

  The space is 9 roles x 54 tools x 256 contexts. Generated.lean writes Cedar's decision as
  `permitted r t c = base r t c.call && gate r t c.env` (the exporter checked that product
  against every one of the 101,376 evaluated requests). So each property is proved in two
  steps: a lemma about `base` (8 call contexts) or `gate` (32 session/case contexts), closed by
  `decide +kernel` (the kernel evaluates every case; no `native_decide`, no extra axioms), and
  the theorem about `permitted`, which follows from it in a line or two. If a policy change
  breaks a property, regenerating Generated.lean makes `lake build` fail.

  What this covers and what it does not: docs/lean-proofs.md.
-/
import AmlPolicy.Generated

namespace AmlPolicy

/-! ## The intended role table (hand-written spec, independent of the generated file) -/

/-- The four raw transaction tools. -/
def transactionTools : List Tool :=
  [.account_summary, .list_transactions, .counterparties, .get_transaction]

/-- The two evidence-ledger tools. -/
def evidenceTools : List Tool := [.list_evidence, .get_evidence]

/-- The six code-derived analytics tools (docs/analytics-tools.md). -/
def analyticsTools : List Tool :=
  [.case_timeline, .flow_summary, .counterparty_risk, .normalise_amounts, .structuring_scan,
   .entity_owner]

/-- The three shape tools the pattern specialist may read (ToolGroup analytics_patterns). -/
def analyticsPatternTools : List Tool := [.case_timeline, .flow_summary, .structuring_scan]

/-- The two reference-corpus tools (memory v2). -/
def referenceTools : List Tool := [.reference_search, .reference_get]

/-- The two entity-graph read tools (memory v2). -/
def graphReadTools : List Tool := [.graph_neighbours, .graph_paths]

/-- The two case-workspace tools (docs/workspace.md). Only the Tool half of a workspace call is
    in the table; its File half (whose file) is checked by SymCC and the tests. -/
def workspaceTools : List Tool := [.ws_read, .ws_write]

/-- Every skill-tool resolution (docs/skills.md): the index, each role's own group, playbooks. -/
def skillTools : List Tool :=
  [.skill_list, .skill_get_case_lead, .skill_get_transaction_analyst,
   .skill_get_pattern_specialist, .skill_get_report_writer, .skill_get_verifier,
   .skill_get_playbooks]

/-- Writes to memory that outlives the case: customer facts, entity-graph edges, bank knowledge
    and analyst preferences (policies/taint.cedar, `taint-no-trusted-write`). -/
def trustedMemoryWrites : List Tool :=
  [.memory_write_customer, .graph_propose_edge, .memory_write_bank_knowledge,
   .memory_write_analyst_prefs]

/-- The tools each role is meant to have (docs/core-gateway.md, docs/core-memory.md,
    docs/memory-v2.md, policy.ROLE_TOOLS plus the memory layers of memory.cedar, the v2
    groups of memory-v2.cedar, the skills groups of skills.cedar, the workspace tools of
    workspace.cedar, and the lead's two orchestrator-run tools: the low-priority recommendation
    and vendor screening). Least privilege: this is the whole list, and nothing else is ever
    permitted. -/
def intended : Role → List Tool
  | .case_lead =>
      [.triage_score, .list_evidence, .get_evidence, .save_draft, .reporting_obligations,
       .memory_search_case, .memory_get_case, .memory_write_case,
       .memory_search_customer, .memory_get_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_search_analyst_prefs, .memory_get_analyst_prefs,
       .memory_facts, .graph_crosscase, .episode_search, .episode_reflect,
       .recommend_low_priority, .vendor_screen,
       .skill_list, .skill_get_case_lead, .skill_get_playbooks] ++
      graphReadTools ++ referenceTools
  | .transaction_analyst =>
      transactionTools ++ analyticsTools ++
      [.reporting_obligations,
       .memory_search_case, .memory_get_case, .memory_write_case,
       .memory_search_customer, .memory_get_customer, .memory_write_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_facts, .graph_propose_edge,
       .ws_read, .ws_write,
       .skill_list, .skill_get_transaction_analyst, .skill_get_playbooks] ++
      graphReadTools ++ referenceTools
  | .pattern_specialist =>
      evidenceTools ++ analyticsPatternTools ++
      [.memory_search_case, .memory_get_case, .memory_write_case,
       .memory_search_customer, .memory_get_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_facts, .graph_propose_edge, .episode_search,
       .skill_list, .skill_get_pattern_specialist, .skill_get_playbooks] ++
      graphReadTools ++ referenceTools
  | .report_writer =>
      evidenceTools ++
      [.memory_search_case, .memory_get_case,
       .memory_search_customer, .memory_get_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_search_analyst_prefs, .memory_get_analyst_prefs,
       .memory_facts, .skill_list, .skill_get_report_writer] ++
      referenceTools
  | .verifier =>
      evidenceTools ++ transactionTools ++ analyticsTools ++
      [.reporting_obligations, .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .ws_read, .skill_list, .skill_get_verifier] ++
      graphReadTools ++ referenceTools
  | .screening_agent => [.web_search]
  | .news_agent => [.web_search, .news_fetch]
  | .no_role => []
  | .other_role => []

/-- The case facts are clear: low priority is possible. -/
def EnvCtx.caseClear (e : EnvCtx) : Bool :=
  e.dutiesChecked && !e.hasOpenDuties && !e.hasNeedsHuman && !e.triageTop

@[reducible] def Ctx.caseClear (c : Ctx) : Bool := c.env.caseClear

/-- The ordinary context: no PII in the arguments, all named accounts in the case, a token
    that may write, an untainted session, and a case whose duties were checked with nothing
    open, nothing that needs a person and triage below the top decile. -/
def benign : Ctx where
  call := { argsContainPii := false, accountsInCase := true, readOnlyToken := false }
  env := { sessionTainted := false, dutiesChecked := true, hasOpenDuties := false,
           hasNeedsHuman := false, triageTop := false }

/-! ## From `base` and `gate` to `permitted` -/

theorem permitted_eq (r : Role) (t : Tool) (c : Ctx) :
    permitted r t c = (base r t c.call && gate r t c.env) := rfl

theorem permitted_true {r : Role} {t : Tool} {c : Ctx} :
    permitted r t c = true ↔ base r t c.call = true ∧ gate r t c.env = true := by
  simp [permitted]

theorem permitted_false_of_base {r : Role} {t : Tool} {c : Ctx} (h : base r t c.call = false) :
    permitted r t c = false := by
  simp [permitted, h]

theorem permitted_false_of_gate {r : Role} {t : Tool} {c : Ctx} (h : gate r t c.env = false) :
    permitted r t c = false := by
  simp [permitted, h]

/-! ## Lemmas on the call part (`base`, 9 x 44 x 8 cases each) -/

theorem base_draft_only :
    ∀ r cc, base r .close_alert cc = false ∧ base r .file_report cc = false ∧
      base r .send_email cc = false ∧ base r .notify_customer cc = false := by
  decide +kernel

theorem base_actions :
    ∀ r t cc, base r t cc = true →
      t.action = .read ∨ t.action = .write_draft ∨ t.action = .recommend_low_priority := by
  decide +kernel

theorem base_no_pii :
    ∀ r t (cc : CallCtx), t.isExternal = true → cc.argsContainPii = true →
      base r t cc = false := by
  decide +kernel

theorem base_no_tipping_off :
    ∀ r t cc, t.isExternal = true → t.isCommunication = true → base r t cc = false := by
  decide +kernel

theorem base_no_communication :
    ∀ r t cc, t.isCommunication = true → base r t cc = false := by
  decide +kernel

theorem base_case_scope :
    ∀ r t (cc : CallCtx), t.touchesAccount = true → cc.accountsInCase = false →
      base r t cc = false := by
  decide +kernel

theorem base_read_only :
    ∀ r t (cc : CallCtx), cc.readOnlyToken = true → base r t cc = true → t.action = .read := by
  decide +kernel

theorem base_least : ∀ r t, (∃ cc, base r t cc = true) ↔ t ∈ intended r := by
  decide +kernel

theorem base_benign : ∀ r t, base r t benign.call = true ↔ t ∈ intended r := by
  decide +kernel

theorem base_default_deny :
    (∀ t cc, base .no_role t cc = false) ∧ (∀ t cc, base .other_role t cc = false) ∧
      (∀ r cc, base r .unknown_tool cc = false) := by
  decide +kernel

theorem base_iff :
    ∀ r t (cc : CallCtx), base r t cc =
      ((intended r).contains t &&
        ((!t.isExternal || !cc.argsContainPii) &&
         (!t.touchesAccount || cc.accountsInCase) &&
         (!cc.readOnlyToken || decide (t.action = .read)))) := by
  decide +kernel

theorem base_single_drafter : ∀ r cc, base r .save_draft cc = true → r = .case_lead := by
  decide +kernel

theorem base_drafter_not_transaction_reader :
    ∀ r cc cc' t, base r .save_draft cc = true → t ∈ transactionTools → base r t cc' = false := by
  decide +kernel

theorem base_verifier_reads_only : ∀ t cc, base .verifier t cc = true → t.action = .read := by
  decide +kernel

theorem base_verifier_independent :
    ∀ cc, base .verifier .memory_search_case cc = false ∧
      base .verifier .memory_get_case cc = false ∧
      base .verifier .memory_search_customer cc = false ∧
      base .verifier .memory_get_customer cc = false := by
  decide +kernel

theorem base_no_shared_memory_write :
    ∀ r cc, base r .memory_write_bank_knowledge cc = false ∧
      base r .memory_write_analyst_prefs cc = false := by
  decide +kernel

theorem base_news_agent :
    ∀ t cc, base .news_agent t cc = true → t = .web_search ∨ t = .news_fetch := by
  decide +kernel

theorem base_obligations :
    ∀ r cc, base r .reporting_obligations cc = true →
      (r = .transaction_analyst ∨ r = .case_lead ∨ r = .verifier) ∧
      ∀ cc', base r .file_report cc' = false := by
  decide +kernel

theorem base_pattern_specialist_analytics :
    ∀ t cc, t ∈ analyticsTools → base .pattern_specialist t cc = true →
      t ∈ analyticsPatternTools := by
  decide +kernel

theorem base_crosscase : ∀ r cc, base r .graph_crosscase cc = true → r = .case_lead := by
  decide +kernel

theorem base_verifier_no_episodes :
    ∀ cc, base .verifier .episode_search cc = false ∧
      base .verifier .episode_reflect cc = false ∧
      base .verifier .graph_crosscase cc = false ∧
      base .verifier .graph_propose_edge cc = false := by
  decide +kernel

theorem base_vendor_case_lead :
    ∀ r t cc, t.isVendor = true → base r t cc = true → r = .case_lead := by
  decide +kernel

theorem base_skills_own_role :
    ∀ r cc, (base r .skill_get_case_lead cc = true → r = .case_lead) ∧
      (base r .skill_get_transaction_analyst cc = true → r = .transaction_analyst) ∧
      (base r .skill_get_pattern_specialist cc = true → r = .pattern_specialist) ∧
      (base r .skill_get_report_writer cc = true → r = .report_writer) ∧
      (base r .skill_get_verifier cc = true → r = .verifier) := by
  decide +kernel

theorem base_low_priority_lead :
    ∀ r cc, base r .recommend_low_priority cc = true → r = .case_lead := by
  decide +kernel

theorem base_low_priority_writable :
    ∀ (cc : CallCtx), cc.readOnlyToken = false → base .case_lead .recommend_low_priority cc = true := by
  decide +kernel

/-! ## Lemmas on the session/case part (`gate`, 9 x 44 x 32 cases each) -/

theorem gate_benign : ∀ r t, gate r t benign.env = true ↔ t ∈ intended r := by
  decide +kernel

theorem gate_iff :
    ∀ r t (e : EnvCtx), gate r t e =
      ((intended r).contains t &&
        ((!e.sessionTainted ||
            (!t.isExternal && !t.isVendor && !trustedMemoryWrites.contains t &&
              decide (t ≠ .recommend_low_priority))) &&
         (decide (t ≠ .recommend_low_priority) || e.caseClear))) := by
  decide +kernel

theorem gate_tainted_no_external :
    ∀ r t (e : EnvCtx), e.sessionTainted = true → t.isExternal = true → gate r t e = false := by
  decide +kernel

theorem gate_tainted_no_vendor :
    ∀ r t (e : EnvCtx), e.sessionTainted = true → t.isVendor = true → gate r t e = false := by
  decide +kernel

theorem gate_tainted_no_trusted_write :
    ∀ r t (e : EnvCtx), e.sessionTainted = true → t ∈ trustedMemoryWrites →
      gate r t e = false := by
  decide +kernel

theorem gate_tainted :
    ∀ r t (e : EnvCtx), e.sessionTainted = true → gate r t e = true →
      t.isExternal = false ∧ t ∉ trustedMemoryWrites := by
  decide +kernel

theorem gate_tainted_no_low_priority :
    ∀ r (e : EnvCtx), e.sessionTainted = true → gate r .recommend_low_priority e = false := by
  decide +kernel

theorem gate_taint_only :
    ∀ r t (e : EnvCtx), t.isExternal = false → t.isVendor = false → t ∉ trustedMemoryWrites →
      t ≠ .recommend_low_priority →
      gate r t { e with sessionTainted := true } = gate r t e := by
  decide +kernel

theorem gate_low_priority :
    ∀ r (e : EnvCtx), gate r .recommend_low_priority e = true →
      e.dutiesChecked = true ∧ e.hasOpenDuties = false ∧ e.hasNeedsHuman = false ∧
        e.triageTop = false ∧ e.sessionTainted = false := by
  decide +kernel

theorem gate_low_priority_clear :
    ∀ (e : EnvCtx), e.caseClear = true → e.sessionTainted = false →
      gate .case_lead .recommend_low_priority e = true := by
  decide +kernel

theorem gate_facts_only_low_priority :
    ∀ r t (e : EnvCtx), t ≠ .recommend_low_priority →
      gate r t { e with dutiesChecked := true, hasOpenDuties := false,
                        hasNeedsHuman := false, triageTop := false } = gate r t e := by
  decide +kernel

/-! ## 1. Draft-only -/

/-- No role is ever permitted close_alert, file_report, send_email or notify_customer. -/
theorem draft_only :
    ∀ r c, permitted r .close_alert c = false ∧ permitted r .file_report c = false ∧
      permitted r .send_email c = false ∧ permitted r .notify_customer c = false := by
  intro r c
  obtain ⟨h1, h2, h3, h4⟩ := base_draft_only r c.call
  exact ⟨permitted_false_of_base h1, permitted_false_of_base h2, permitted_false_of_base h3,
    permitted_false_of_base h4⟩

/-- More generally: no tool whose action is a decision (close_alert, file_report,
    send_external) is ever permitted. Agents read and draft; the only other action is the
    low-priority recommendation, which still sends the case to a person. -/
theorem draft_only_actions :
    ∀ r t c, permitted r t c = true →
      t.action = .read ∨ t.action = .write_draft ∨ t.action = .recommend_low_priority :=
  fun r t c h => base_actions r t c.call (permitted_true.mp h).1

/-! ## 2. No PII to external tools -/

theorem no_pii_to_external :
    ∀ r t c, t.isExternal = true → c.argsContainPii = true → permitted r t c = false :=
  fun r t c h1 h2 => permitted_false_of_base (base_no_pii r t c.call h1 h2)

/-! ## 3. No tipping off -/

theorem no_tipping_off :
    ∀ r t c, t.isExternal = true → t.isCommunication = true → permitted r t c = false :=
  fun r t c h1 h2 => permitted_false_of_base (base_no_tipping_off r t c.call h1 h2)

/-- Stronger, for the current catalog: no communication tool at all is ever permitted. -/
theorem no_communication :
    ∀ r t c, t.isCommunication = true → permitted r t c = false :=
  fun r t c h => permitted_false_of_base (base_no_communication r t c.call h)

/-! ## 4. Case scope -/

theorem case_scope :
    ∀ r t c, t.touchesAccount = true → c.accountsInCase = false → permitted r t c = false :=
  fun r t c h1 h2 => permitted_false_of_base (base_case_scope r t c.call h1 h2)

/-! ## 5. Read-only tokens -/

theorem read_only_token :
    ∀ r t c, c.readOnlyToken = true → permitted r t c = true → t.action = .read :=
  fun r t c h1 h2 => base_read_only r t c.call h1 (permitted_true.mp h2).1

/-! ## 6. Least privilege per role -/

/-- The table is tight: in the ordinary context every intended tool is actually permitted
    (no role is left without the tools the docs promise it), and nothing else is. -/
theorem intended_usable :
    ∀ r t, permitted r t benign = true ↔ t ∈ intended r := by
  intro r t
  rw [permitted_true, base_benign, gate_benign]
  exact and_self_iff

/-- The tools a role can use in some context are exactly `intended r`. -/
theorem least_privilege :
    ∀ r t, (∃ c, permitted r t c = true) ↔ t ∈ intended r := by
  intro r t
  constructor
  · intro ⟨c, h⟩
    exact (base_least r t).mp ⟨c.call, (permitted_true.mp h).1⟩
  · intro h
    exact ⟨benign, (intended_usable r t).mpr h⟩

/-- Default deny: a token with no trusted role, a role string no policy names, and a tool the
    gateway cannot classify, get nothing. -/
theorem default_deny :
    (∀ t c, permitted .no_role t c = false) ∧ (∀ t c, permitted .other_role t c = false) ∧
      (∀ r c, permitted r .unknown_tool c = false) := by
  obtain ⟨h1, h2, h3⟩ := base_default_deny
  exact ⟨fun t c => permitted_false_of_base (h1 t c.call),
    fun t c => permitted_false_of_base (h2 t c.call),
    fun r c => permitted_false_of_base (h3 r c.call)⟩

/-- Full characterization: Cedar's decision is the role table, cut down by exactly the
    context rules: no PII to external tools, case scope, read-only tokens, the three taint rules
    and the case facts for a low-priority recommendation. Draft-only and no-tipping-off are
    already inside the role table (no role lists such a tool). -/
theorem permitted_iff :
    ∀ r t c, permitted r t c =
      ((intended r).contains t &&
        (!t.isExternal || !c.argsContainPii) &&
        (!t.touchesAccount || c.accountsInCase) &&
        (!c.readOnlyToken || decide (t.action = .read)) &&
        (!c.sessionTainted ||
          (!t.isExternal && !t.isVendor && !trustedMemoryWrites.contains t &&
            decide (t ≠ .recommend_low_priority))) &&
        (decide (t ≠ .recommend_low_priority) || c.caseClear)) := by
  intro r t c
  rw [permitted_eq, base_iff, gate_iff]
  cases (intended r).contains t <;> simp [Bool.and_assoc]

/-! ## 7. Separation of duties

The policies have no agent "approver": every decision (closing, filing, sending) is the human
analyst's, which `draft_only` covers. The role-level separations the policies do give are: -/

/-- Only the case lead can save the case draft. -/
theorem sod_single_drafter :
    ∀ r c, permitted r .save_draft c = true → r = .case_lead :=
  fun r c h => base_single_drafter r c.call (permitted_true.mp h).1

/-- The drafter cannot check the draft against raw records: no role that may save the draft
    may read any transaction tool, in any context. -/
theorem sod_drafter_not_transaction_reader :
    ∀ r c c' t, permitted r .save_draft c = true → t ∈ transactionTools →
      permitted r t c' = false :=
  fun r c c' t h ht => permitted_false_of_base
    (base_drafter_not_transaction_reader r c.call c'.call t (permitted_true.mp h).1 ht)

/-- The verifier (the role that re-checks cited records against raw transactions) writes
    nothing: no draft, no working notes, no customer facts. -/
theorem sod_verifier_writes_nothing :
    ∀ t c, permitted .verifier t c = true → t.action = .read :=
  fun t c h => base_verifier_reads_only t c.call (permitted_true.mp h).1

/-- The verifier is independent of the agents it checks: it cannot read the case's working
    notes or the customer facts the other agents wrote (memory.cedar). -/
theorem sod_verifier_independent :
    ∀ c, permitted .verifier .memory_search_case c = false ∧
      permitted .verifier .memory_get_case c = false ∧
      permitted .verifier .memory_search_customer c = false ∧
      permitted .verifier .memory_get_customer c = false := by
  intro c
  obtain ⟨h1, h2, h3, h4⟩ := base_verifier_independent c.call
  exact ⟨permitted_false_of_base h1, permitted_false_of_base h2, permitted_false_of_base h3,
    permitted_false_of_base h4⟩

/-- No role can both save the draft and act as the verifier, in the sense of holding the
    verifier's distinguishing capability (reading raw transactions). This is
    `sod_drafter_not_transaction_reader` restated per role. -/
theorem sod_no_role_drafts_and_verifies :
    ∀ r, ¬ ((∃ c, permitted r .save_draft c = true) ∧
            (∃ c t, t ∈ transactionTools ∧ permitted r t c = true)) := by
  intro r ⟨⟨c, h1⟩, ⟨c', t, ht, h2⟩⟩
  rw [sod_drafter_not_transaction_reader r c c' t h1 ht] at h2
  exact absurd h2 (by decide)

/-! ## Memory layers (memory.cedar) -/

/-- No agent role writes bank knowledge or analyst preferences. -/
theorem no_agent_writes_shared_memory :
    ∀ r c, permitted r .memory_write_bank_knowledge c = false ∧
      permitted r .memory_write_analyst_prefs c = false := by
  intro r c
  obtain ⟨h1, h2⟩ := base_no_shared_memory_write r c.call
  exact ⟨permitted_false_of_base h1, permitted_false_of_base h2⟩

/-- The untrusted-zone news agent touches no memory tool. -/
theorem news_agent_no_memory :
    ∀ t c, permitted .news_agent t c = true → t = .web_search ∨ t = .news_fetch :=
  fun t c h => base_news_agent t c.call (permitted_true.mp h).1

/-! ## Reporting obligations, analytics and memory v2 -/

/-- Only the transaction analyst, the case lead and the verifier read the FINTRAC reporting
    duties, and none of them can file a report. -/
theorem obligations_readers_cannot_file :
    ∀ r c, permitted r .reporting_obligations c = true →
      (r = .transaction_analyst ∨ r = .case_lead ∨ r = .verifier) ∧
      ∀ c', permitted r .file_report c' = false := by
  intro r c h
  obtain ⟨h1, h2⟩ := base_obligations r c.call (permitted_true.mp h).1
  exact ⟨h1, fun c' => permitted_false_of_base (h2 c'.call)⟩

/-- The pattern specialist reads only the three shape analytics tools. -/
theorem pattern_specialist_shape_analytics_only :
    ∀ t c, t ∈ analyticsTools → permitted .pattern_specialist t c = true →
      t ∈ analyticsPatternTools :=
  fun t c ht h => base_pattern_specialist_analytics t c.call ht (permitted_true.mp h).1

/-- Cross-case counts are the case lead's only (decision 2, 2026-12-29). -/
theorem crosscase_case_lead_only :
    ∀ r c, permitted r .graph_crosscase c = true → r = .case_lead :=
  fun r c h => base_crosscase r c.call (permitted_true.mp h).1

/-- ELMI independence for memory v2: the verifier never reads episodes of earlier cases or the
    cross-case counts, and proposes no graph edges. -/
theorem sod_verifier_no_episodes :
    ∀ c, permitted .verifier .episode_search c = false ∧
      permitted .verifier .episode_reflect c = false ∧
      permitted .verifier .graph_crosscase c = false ∧
      permitted .verifier .graph_propose_edge c = false := by
  intro c
  obtain ⟨h1, h2, h3, h4⟩ := base_verifier_no_episodes c.call
  exact ⟨permitted_false_of_base h1, permitted_false_of_base h2, permitted_false_of_base h3,
    permitted_false_of_base h4⟩

/-- Vendor screening is the case lead's only (an orchestrator-run node, docs/a2a.md). -/
theorem vendor_case_lead_only :
    ∀ r t c, t.isVendor = true → permitted r t c = true → r = .case_lead :=
  fun r t c hv h => base_vendor_case_lead r t c.call hv (permitted_true.mp h).1

/-- Each role reads only its own skills (policies/skills.cedar): another role's skill reads
    like an unknown one. -/
theorem skills_own_role_only :
    ∀ r c, (permitted r .skill_get_case_lead c = true → r = .case_lead) ∧
      (permitted r .skill_get_transaction_analyst c = true → r = .transaction_analyst) ∧
      (permitted r .skill_get_pattern_specialist c = true → r = .pattern_specialist) ∧
      (permitted r .skill_get_report_writer c = true → r = .report_writer) ∧
      (permitted r .skill_get_verifier c = true → r = .verifier) := by
  intro r c
  obtain ⟨h1, h2, h3, h4, h5⟩ := base_skills_own_role r c.call
  exact ⟨fun h => h1 (permitted_true.mp h).1, fun h => h2 (permitted_true.mp h).1,
    fun h => h3 (permitted_true.mp h).1, fun h => h4 (permitted_true.mp h).1,
    fun h => h5 (permitted_true.mp h).1⟩

/-! ## Session taint (policies/taint.cedar) -/

/-- A tainted session (it has received a memo, an outside result, or an untrusted memory item
    or file) is never permitted an external tool, for any role. -/
theorem tainted_no_external :
    ∀ r t c, c.sessionTainted = true → t.isExternal = true → permitted r t c = false :=
  fun r t c h1 h2 => permitted_false_of_gate (gate_tainted_no_external r t c.env h1 h2)

/-- A tainted session never sends anything to the outside screening vendor (taint-no-vendor):
    vendor screening runs in a fresh session, before any untrusted text is read. -/
theorem tainted_no_vendor :
    ∀ r t c, c.sessionTainted = true → t.isVendor = true → permitted r t c = false :=
  fun r t c h1 h2 => permitted_false_of_gate (gate_tainted_no_vendor r t c.env h1 h2)

/-- A tainted session never writes customer facts, entity-graph edges, bank knowledge or
    analyst preferences. -/
theorem tainted_no_trusted_memory_write :
    ∀ r t c, c.sessionTainted = true → t ∈ trustedMemoryWrites → permitted r t c = false :=
  fun r t c h1 h2 => permitted_false_of_gate (gate_tainted_no_trusted_write r t c.env h1 h2)

/-- Both taint rules in one statement (used by `Token.chain_tainted`). -/
theorem tainted_permits :
    ∀ r t c, c.sessionTainted = true → permitted r t c = true →
      t.isExternal = false ∧ t ∉ trustedMemoryWrites :=
  fun r t c h1 h2 => gate_tainted r t c.env h1 (permitted_true.mp h2).2

/-- A tainted session never recommends low priority (taint-no-low-priority): text that may
    have steered the case lead cannot also lower the case's place in the queue. -/
theorem tainted_no_low_priority :
    ∀ r c, c.sessionTainted = true → permitted r .recommend_low_priority c = false :=
  fun r c h => permitted_false_of_gate (gate_tainted_no_low_priority r c.env h)

/-- Taint takes nothing else away: the same request from a tainted session gets exactly the
    same decision on every tool that is neither external, nor the vendor, nor a trusted-memory
    write, nor the low-priority recommendation (reads, case notes, drafts, workspace notes,
    skills). -/
theorem taint_only_blocks_external_and_trusted_writes :
    ∀ r t c, t.isExternal = false → t.isVendor = false → t ∉ trustedMemoryWrites →
      t ≠ .recommend_low_priority →
      permitted r t ⟨c.call, { c.env with sessionTainted := true }⟩ = permitted r t c := by
  intro r t c h1 hv h2 hl
  show (base r t c.call && gate r t { c.env with sessionTainted := true }) =
    (base r t c.call && gate r t c.env)
  rw [gate_taint_only r t c.env h1 hv h2 hl]

/-! ## Low-priority recommendations (policies/low-priority.cedar) -/

/-- A permitted low-priority recommendation means the duties were checked, none is open,
    nothing needs a person, triage is below the top decile and the session is untainted; and
    it was the case lead. -/
theorem low_priority_requires_clear_case :
    ∀ r c, permitted r .recommend_low_priority c = true →
      r = .case_lead ∧ c.dutiesChecked = true ∧ c.hasOpenDuties = false ∧
        c.hasNeedsHuman = false ∧ c.triageTop = false ∧ c.sessionTainted = false := by
  intro r c h
  obtain ⟨hb, hg⟩ := permitted_true.mp h
  exact ⟨base_low_priority_lead r c.call hb, gate_low_priority r c.env hg⟩

/-- Unchecked duties (the Lean tool failed, was denied or never ran) block low priority. -/
theorem unchecked_blocks_low_priority :
    ∀ r c, c.dutiesChecked = false → permitted r .recommend_low_priority c = false := by
  intro r c h
  cases hp : permitted r .recommend_low_priority c
  · rfl
  · have := (low_priority_requires_clear_case r c hp).2.1
    rw [h] at this
    exact absurd this (by decide)

/-- An open reporting duty or a judgement item blocks low priority. -/
theorem duty_blocks_low_priority :
    ∀ r c, (c.hasOpenDuties = true ∨ c.hasNeedsHuman = true) →
      permitted r .recommend_low_priority c = false := by
  intro r c h
  cases hp : permitted r .recommend_low_priority c
  · rfl
  · obtain ⟨_, _, h1, h2, _⟩ := low_priority_requires_clear_case r c hp
    cases h with
    | inl h => rw [h] at h1; exact absurd h1 (by decide)
    | inr h => rw [h] at h2; exact absurd h2 (by decide)

/-- A top-decile triage score blocks low priority. -/
theorem triage_blocks_low_priority :
    ∀ r c, c.triageTop = true → permitted r .recommend_low_priority c = false := by
  intro r c h
  cases hp : permitted r .recommend_low_priority c
  · rfl
  · have := (low_priority_requires_clear_case r c hp).2.2.2.2.1
    rw [h] at this
    exact absurd this (by decide)

/-- The rule is not vacuous: a writable case lead in an untainted session on a clear case is
    permitted, whatever the PII flag (the tool names no account). -/
theorem low_priority_usable :
    ∀ c, c.readOnlyToken = false → c.caseClear = true → c.sessionTainted = false →
      permitted .case_lead .recommend_low_priority c = true :=
  fun c h1 h2 h3 => permitted_true.mpr
    ⟨base_low_priority_writable c.call h1, gate_low_priority_clear c.env h2 h3⟩

/-- The case facts are read only for the low-priority recommendation: on every other tool the
    decision does not depend on them. -/
theorem case_facts_only_gate_low_priority :
    ∀ r t c, t ≠ .recommend_low_priority →
      permitted r t ⟨c.call, { c.env with dutiesChecked := true, hasOpenDuties := false,
                                          hasNeedsHuman := false, triageTop := false }⟩ =
        permitted r t c := by
  intro r t c h
  show (base r t c.call && gate r t { c.env with dutiesChecked := true, hasOpenDuties := false,
                                                 hasNeedsHuman := false, triageTop := false }) =
    (base r t c.call && gate r t c.env)
  rw [gate_facts_only_low_priority r t c.env h]

/-- The generated count matches the table: summed over every (role, tool), the permitted
    contexts are the permitted call contexts times the permitted session/case contexts. -/
theorem permittedCount_eq :
    ((Enum.all : List Role).map fun r => (Enum.all : List Tool).map fun t =>
      ((Enum.all : List CallCtx).filter fun cc => base r t cc).length *
      ((Enum.all : List EnvCtx).filter fun e => gate r t e).length).flatten.sum
      = permittedCount := by
  decide +kernel

end AmlPolicy
