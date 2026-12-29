/-
  Access-control properties of the Cedar policy table (Generated.lean), checked by Lean.

  Every theorem here quantifies over the whole finite space (9 roles x 43 tools x 8 contexts)
  and is closed by `decide`: Lean evaluates the statement on every case. If a policy change
  breaks a property, regenerating Generated.lean makes `lake build` fail on that theorem.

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

/-- The tools each role is meant to have (docs/core-gateway.md, docs/core-memory.md,
    docs/memory-v2.md, policy.ROLE_TOOLS plus the memory layers of memory.cedar and the v2
    groups of memory-v2.cedar). Least privilege: this is the whole list, and nothing else is ever
    permitted. -/
def intended : Role → List Tool
  | .case_lead =>
      [.triage_score, .list_evidence, .get_evidence, .save_draft, .reporting_obligations,
       .memory_search_case, .memory_get_case, .memory_write_case,
       .memory_search_customer, .memory_get_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_search_analyst_prefs, .memory_get_analyst_prefs,
       .memory_facts, .graph_crosscase, .episode_search, .episode_reflect] ++
      graphReadTools ++ referenceTools
  | .transaction_analyst =>
      transactionTools ++ analyticsTools ++
      [.reporting_obligations,
       .memory_search_case, .memory_get_case, .memory_write_case,
       .memory_search_customer, .memory_get_customer, .memory_write_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_facts, .graph_propose_edge] ++
      graphReadTools ++ referenceTools
  | .pattern_specialist =>
      evidenceTools ++ analyticsPatternTools ++
      [.memory_search_case, .memory_get_case, .memory_write_case,
       .memory_search_customer, .memory_get_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_facts, .graph_propose_edge, .episode_search] ++
      graphReadTools ++ referenceTools
  | .report_writer =>
      evidenceTools ++
      [.memory_search_case, .memory_get_case,
       .memory_search_customer, .memory_get_customer,
       .memory_search_bank_knowledge, .memory_get_bank_knowledge,
       .memory_search_analyst_prefs, .memory_get_analyst_prefs,
       .memory_facts] ++
      referenceTools
  | .verifier =>
      evidenceTools ++ transactionTools ++ analyticsTools ++
      [.reporting_obligations, .memory_search_bank_knowledge, .memory_get_bank_knowledge] ++
      graphReadTools ++ referenceTools
  | .screening_agent => [.web_search]
  | .news_agent => [.web_search, .news_fetch]
  | .no_role => []
  | .other_role => []

/-- The ordinary context: no PII in the arguments, all named accounts in the case, a token
    that may write. -/
def benign : Ctx := ⟨false, true, false⟩

/-! ## 1. Draft-only -/

/-- No role is ever permitted close_alert, file_report, send_email or notify_customer. -/
theorem draft_only :
    ∀ r c, permitted r .close_alert c = false ∧ permitted r .file_report c = false ∧
      permitted r .send_email c = false ∧ permitted r .notify_customer c = false := by
  decide

/-- More generally: no tool whose action is a decision (close_alert, file_report,
    send_external) is ever permitted. Agents only read and draft. -/
theorem draft_only_actions :
    ∀ r t c, permitted r t c = true → t.action = .read ∨ t.action = .write_draft := by
  decide

/-! ## 2. No PII to external tools -/

theorem no_pii_to_external :
    ∀ r t c, t.isExternal = true → c.argsContainPii = true → permitted r t c = false := by
  decide

/-! ## 3. No tipping off -/

theorem no_tipping_off :
    ∀ r t c, t.isExternal = true → t.isCommunication = true → permitted r t c = false := by
  decide

/-- Stronger, for the current catalog: no communication tool at all is ever permitted. -/
theorem no_communication :
    ∀ r t c, t.isCommunication = true → permitted r t c = false := by
  decide

/-! ## 4. Case scope -/

theorem case_scope :
    ∀ r t c, t.touchesAccount = true → c.accountsInCase = false → permitted r t c = false := by
  decide

/-! ## 5. Read-only tokens -/

theorem read_only_token :
    ∀ r t c, c.readOnlyToken = true → permitted r t c = true → t.action = .read := by
  decide

/-! ## 6. Least privilege per role -/

/-- The tools a role can use in some context are exactly `intended r`. -/
theorem least_privilege :
    ∀ r t, (∃ c, permitted r t c = true) ↔ t ∈ intended r := by
  decide

/-- The table is tight the other way too: in the ordinary context every intended tool is
    actually permitted (no role is left without the tools the docs promise it). -/
theorem intended_usable :
    ∀ r t, permitted r t benign = true ↔ t ∈ intended r := by
  decide

/-- Default deny: a token with no trusted role, a role string no policy names, and a tool the
    gateway cannot classify, get nothing. -/
theorem default_deny :
    (∀ t c, permitted .no_role t c = false) ∧ (∀ t c, permitted .other_role t c = false) ∧
      (∀ r c, permitted r .unknown_tool c = false) := by
  decide

/-- Full characterization: Cedar's decision is the role table, cut down by exactly the four
    context rules (no PII to external tools, case scope, read-only tokens). Draft-only and
    no-tipping-off are already inside the role table (no role lists such a tool). -/
theorem permitted_iff :
    ∀ r t c, permitted r t c =
      ((intended r).contains t &&
        (!t.isExternal || !c.argsContainPii) &&
        (!t.touchesAccount || c.accountsInCase) &&
        (!c.readOnlyToken || decide (t.action = .read))) := by
  decide

/-! ## 7. Separation of duties

The policies have no agent "approver": every decision (closing, filing, sending) is the human
analyst's, which `draft_only` covers. The role-level separations the policies do give are: -/

/-- Only the case lead can save the case draft. -/
theorem sod_single_drafter :
    ∀ r c, permitted r .save_draft c = true → r = .case_lead := by
  decide

/-- The drafter cannot check the draft against raw records: no role that may save the draft
    may read any transaction tool, in any context. -/
theorem sod_drafter_not_transaction_reader :
    ∀ r c c' t, permitted r .save_draft c = true → t ∈ transactionTools →
      permitted r t c' = false := by
  decide

/-- The verifier (the role that re-checks cited records against raw transactions) writes
    nothing: no draft, no working notes, no customer facts. -/
theorem sod_verifier_writes_nothing :
    ∀ t c, permitted .verifier t c = true → t.action = .read := by
  decide

/-- The verifier is independent of the agents it checks: it cannot read the case's working
    notes or the customer facts the other agents wrote (memory.cedar). -/
theorem sod_verifier_independent :
    ∀ c, permitted .verifier .memory_search_case c = false ∧
      permitted .verifier .memory_get_case c = false ∧
      permitted .verifier .memory_search_customer c = false ∧
      permitted .verifier .memory_get_customer c = false := by
  decide

/-- No role can both save the draft and act as the verifier, in the sense of holding the
    verifier's distinguishing capability (reading raw transactions). This is
    `sod_drafter_not_transaction_reader` restated per role. -/
theorem sod_no_role_drafts_and_verifies :
    ∀ r, ¬ ((∃ c, permitted r .save_draft c = true) ∧
            (∃ c t, t ∈ transactionTools ∧ permitted r t c = true)) := by
  decide

/-! ## Memory layers (memory.cedar) -/

/-- No agent role writes bank knowledge or analyst preferences. -/
theorem no_agent_writes_shared_memory :
    ∀ r c, permitted r .memory_write_bank_knowledge c = false ∧
      permitted r .memory_write_analyst_prefs c = false := by
  decide

/-- The untrusted-zone news agent touches no memory tool. -/
theorem news_agent_no_memory :
    ∀ t c, permitted .news_agent t c = true → t = .web_search ∨ t = .news_fetch := by
  decide

/-! ## Reporting obligations, analytics and memory v2 -/

/-- Only the transaction analyst, the case lead and the verifier read the FINTRAC reporting
    duties, and none of them can file a report. -/
theorem obligations_readers_cannot_file :
    ∀ r c, permitted r .reporting_obligations c = true →
      (r = .transaction_analyst ∨ r = .case_lead ∨ r = .verifier) ∧
      ∀ c', permitted r .file_report c' = false := by
  decide

/-- The pattern specialist reads only the three shape analytics tools. -/
theorem pattern_specialist_shape_analytics_only :
    ∀ t c, t ∈ analyticsTools → permitted .pattern_specialist t c = true →
      t ∈ analyticsPatternTools := by
  decide

/-- Cross-case counts are the case lead's only (decision 2, 2026-12-29). -/
theorem crosscase_case_lead_only :
    ∀ r c, permitted r .graph_crosscase c = true → r = .case_lead := by
  decide

/-- ELMI independence for memory v2: the verifier never reads episodes of earlier cases or the
    cross-case counts, and proposes no graph edges. -/
theorem sod_verifier_no_episodes :
    ∀ c, permitted .verifier .episode_search c = false ∧
      permitted .verifier .episode_reflect c = false ∧
      permitted .verifier .graph_crosscase c = false ∧
      permitted .verifier .graph_propose_edge c = false := by
  decide

/-- The generated table and these theorems agree on its size. -/
theorem permittedCount_eq :
    ((Enum.all : List Role).map fun r => (Enum.all : List Tool).map fun t =>
      ((Enum.all : List Ctx).filter fun c => permitted r t c).length).flatten.sum
      = permittedCount := by
  decide +kernel

end AmlPolicy
