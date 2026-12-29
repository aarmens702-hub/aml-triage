// Low-priority recommendations (the recommendation fail-safe, moved from Python into policy so the
// Lean table and SymCC cover it). A case leaves the investigation as escalate_for_review or
// low_priority_for_review; both mean a person reviews it. Before the orchestrator records
// low_priority_for_review it asks the gateway for action recommend_low_priority (tool
// recommend_low_priority, ToolGroup "recommendation") with principal = the case lead. The facts
// come from <case_dir>/case_facts.json, written by the orchestrator from code output and read by
// the gateway only (docs/core-gateway.md, "Case facts"). A missing or tampered file reads as
// "duties not checked". Decision 1 (2026-12-29): only real open duties and judgement items
// count; data_warnings are not in the facts and never block. The Python fail-safe
// (orchestrator.recommend) keeps its own copy of each rule as a second line.

// The case lead may recommend low priority, subject to every forbid below.
@id("role-case-lead-low-priority")
@reason("the case lead may recommend that a case be reviewed at low priority")
permit (principal, action == Action::"recommend_low_priority", resource in ToolGroup::"recommendation")
when { principal.role == "case_lead" };

// A case whose reporting duties were never checked (the Lean tool failed, was denied, or never
// ran) cannot be marked low priority.
@id("duties-must-be-checked")
@reason("the reporting duties of this case were not checked, so it cannot be marked low priority")
forbid (principal, action, resource)
when { action == Action::"recommend_low_priority" || resource in ToolGroup::"recommendation" }
unless { context.case.duties_checked };

// An open FINTRAC reporting duty, or a judgement item that needs a person, blocks low priority.
// `!= 0` rather than `> 0`: a count the gateway never sends (negative) blocks too.
@id("duty-blocks-low-priority")
@reason("the case has an open reporting duty or an item that needs a person, so it cannot be marked low priority")
forbid (principal, action, resource)
when {
  (action == Action::"recommend_low_priority" || resource in ToolGroup::"recommendation") &&
  (context.case.open_duties != 0 || context.case.needs_human != 0)
};

// A top-decile triage score (re-ranker percentile >= 90, FAILSAFE_TRIAGE_PERCENTILE) blocks low
// priority, whatever the lead says (security review, finding 6). A negative percentile (never
// sent by the gateway) blocks too.
@id("triage-blocks-low-priority")
@reason("the alert's triage score is in the top 10%, so it cannot be marked low priority")
forbid (principal, action, resource)
when {
  (action == Action::"recommend_low_priority" || resource in ToolGroup::"recommendation") &&
  (context.case.triage_percentile >= 90 || context.case.triage_percentile < 0)
};
