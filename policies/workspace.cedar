// Case workspace (agent/workspace_server.py, core/workspace.py, docs/workspace.md).
// Two requests per ws_* call: the Tool request (may this role use the workspace tools at all?)
// and a File request (may it touch this file?). Both must allow. Default deny, forbid wins.

// Tool level. The transaction analyst keeps working notes and pages large results. The
// verifier pages large results (its own list_transactions calls get offloaded too) but writes
// nothing. The lead, writer and pattern specialist get no workspace tools: the lead never sees
// free text, and the writer drafts from the evidence ledger only.
@id("role-workspace-read")
@reason("the transaction analyst and the verifier may read the case workspace (own notes, stored results)")
permit (principal, action == Action::"read", resource in ToolGroup::"workspace")
when { ["transaction_analyst", "verifier"].contains(principal.role) };

@id("role-workspace-write")
@reason("the transaction analyst may keep working notes in its own scratch area")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"workspace")
when { principal.role == "transaction_analyst" };

// File level. An agent reads and writes its own scratch notes, in its own case.
@id("ws-scratch-owner")
@reason("an agent may read and write its own scratch notes")
permit (principal, action in [Action::"read", Action::"write_draft"], resource is File)
when {
  resource.area == "scratch" &&
  resource.owner == principal &&
  resource.case_id == principal.case_id
};

// Stored tool results (offloaded by the gateway after its case filter) are readable by the two
// roles that read transactions. The case lead never reads raw transactions.
@id("ws-results-read")
@reason("the transaction analyst and the verifier may read stored tool results of their case")
permit (principal, action == Action::"read", resource is File)
when {
  resource.area == "results" &&
  resource.case_id == principal.case_id &&
  ["transaction_analyst", "verifier"].contains(principal.role)
};

// Never another agent's scratch, read or write: that would be a free-text channel between
// agents (cross-agent injection through files). Hand-offs go through handoff/, which only the
// orchestrator writes from typed outputs.
@id("ws-no-cross-agent-scratch")
@reason("reading or writing another agent's scratch is never permitted; hand-offs go through the orchestrator")
forbid (principal, action, resource is File)
when { resource.area == "scratch" }
unless { resource.owner == principal };

// One writer per path: agents write only scratch. Results (gateway), handoffs (orchestrator),
// drafts (evidence server), the ledger, review and reports all have another single writer.
@id("ws-write-scratch-only")
@reason("agents write only their own scratch notes; every other workspace path has another single writer")
forbid (principal, action, resource is File)
when { action != Action::"read" && resource.area != "scratch" };

// A workspace file belongs to one case.
@id("ws-same-case")
@reason("workspace files belong to one case")
forbid (principal, action, resource is File)
unless { resource.case_id == principal.case_id };
