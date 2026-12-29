// Role-based tool sets (least privilege / separation of duties). Each role gets only the tool
// groups its job needs. principal.role is the role signed into the agent's capability token
// (core/identity.py); an agent whose token carries no role has role "" and matches nothing.
// These are the only permits: anything not matched here is denied (see default-deny.cedar), and
// the forbid policies override every permit.

// Transaction analyst: follows the money with the four past-only transaction tools.
@id("role-transaction-analyst")
@reason("transaction analysts may read transaction data")
permit (principal, action == Action::"read", resource in ToolGroup::"transaction")
when { principal.role == "transaction_analyst" };

// Pattern specialist: names the typology from the analyst's structured findings (the evidence
// ledger); it does not query raw transactions itself.
@id("role-pattern-specialist")
@reason("pattern specialists may read the evidence ledger")
permit (principal, action == Action::"read", resource in ToolGroup::"evidence")
when { principal.role == "pattern_specialist" };

// Report writer: may cite only evidence already in the ledger, so it reads evidence only.
@id("role-report-writer")
@reason("report writers may read the evidence ledger")
permit (principal, action == Action::"read", resource in ToolGroup::"evidence")
when { principal.role == "report_writer" };

// Verifier: checks every cited record field by field, so it reads evidence and transactions.
@id("role-verifier")
@reason("verifiers may read evidence and transaction data")
permit (principal, action == Action::"read", resource)
when {
  principal.role == "verifier" &&
  (resource in ToolGroup::"evidence" || resource in ToolGroup::"transaction")
};

// Case lead: reads triage scores and structured evidence, never raw transactions.
@id("role-case-lead-read")
@reason("the case lead may read triage scores and the evidence ledger")
permit (principal, action == Action::"read", resource)
when {
  principal.role == "case_lead" &&
  (resource in ToolGroup::"triage" || resource in ToolGroup::"evidence")
};

// Case lead: assembles the case draft for the human analyst.
@id("role-case-lead-draft")
@reason("the case lead may save the case draft")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"drafts")
when { principal.role == "case_lead" };

// Screening agent (demo only, synthetic data): sanctions and watch-list lookups, done with the
// demo web_search tool (ToolGroup "screening"). no-pii-to-external still applies.
@id("role-screening-agent")
@reason("screening agents may run sanctions and watch-list lookups")
permit (principal, action == Action::"read", resource in ToolGroup::"screening")
when { principal.role == "screening_agent" };

// News agent (demo only, untrusted zone): outside research (web_search, news_fetch).
// no-pii-to-external still applies.
@id("role-news-agent")
@reason("news agents may run outside research tools")
permit (principal, action == Action::"read", resource in ToolGroup::"external_research")
when { principal.role == "news_agent" };

// Reporting obligations (FINTRAC duties from the Lean AmlRules checker): read by the analyst,
// the case lead and the verifier. The report writer cites rule:<id> from the hand-off instead.
// Nobody files: draft-only still forbids file_report.
@id("role-obligations-read")
@reason("the transaction analyst, case lead and verifier may read FINTRAC reporting duties")
permit (principal, action == Action::"read", resource in ToolGroup::"obligations")
when {
  principal.role == "transaction_analyst" ||
  principal.role == "case_lead" ||
  principal.role == "verifier"
};

// Analytics (code-derived summaries of past, in-case transactions; no labels, no model). The
// analyst follows the money with them; the verifier re-checks flow, structuring, duty-amount and
// same-owner claims from the same code.
@id("role-analytics")
@reason("transaction analysts and verifiers may read the code-derived case analytics")
permit (principal, action == Action::"read", resource in ToolGroup::"analytics")
when { principal.role == "transaction_analyst" || principal.role == "verifier" };

// The pattern specialist reads the shape tools only (timeline, flow, structuring): derived
// structure and ids, not raw records.
@id("role-pattern-specialist-analytics")
@reason("pattern specialists may read flow shape, timeline and structuring summaries")
permit (principal, action == Action::"read", resource in ToolGroup::"analytics_patterns")
when { principal.role == "pattern_specialist" };

// Case facts and recommend_low_priority: policies/low-priority.cedar. Session taint:
// policies/taint.cedar.

// Case lead (demo only): screens case parties with the outside vendor over A2A. The tool server
// sends only pairwise party aliases and labels the reply untrusted (docs/a2a.md). Run as an
// orchestrator node in a fresh, untainted session, never offered to a model
// (policy.ORCHESTRATOR_TOOLS).
@id("role-case-lead-vendor-screen")
@reason("the case lead may screen case parties with the outside screening vendor")
permit (principal, action == Action::"read", resource in ToolGroup::"vendor_screening")
when { principal.role == "case_lead" };

// Workspace (ws_read, ws_write): policies/workspace.cedar. Skills: policies/skills.cedar.
