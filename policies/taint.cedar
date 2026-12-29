// Session taint (Rule of Two at session level; FIDES-style labels). The gateway sets
// context.session.tainted for the rest of an agent's connection once any result it released
// carried untrusted text: a payment memo, an external tool's result, a memory item labelled
// untrusted, or a workspace file labelled untrusted (docs/core-gateway.md, "Session taint").
// Injected text can then still be read, but it can no longer leave the bank through a tool, or be
// laundered into memory that later cases treat as fact. Both rules read only the context the
// gateway computes, so the model cannot clear them.

// No external tool after untrusted text. no-pii-to-external catches customer ids by pattern; this
// rule does not depend on spotting them: a tainted session sends nothing outside the bank.
@id("taint-no-external")
@reason("this session has read untrusted text (a memo, an outside result, or an untrusted memory item or file), so it may not use tools that send anything outside the bank")
forbid (principal, action, resource)
when { context.session.tainted && resource.tags.contains("external") };

// No trusted-memory write after untrusted text. Customer facts and entity-graph edges outlive the
// case; bank knowledge and analyst preferences are already closed to every agent. The memory
// server would label such a write untrusted (taint on read); the gateway refuses it outright.
@id("taint-no-trusted-write")
@reason("this session has read untrusted text, so it may not write customer facts, entity-graph edges or other memory that outlives the case")
forbid (principal, action, resource)
when {
  context.session.tainted &&
  (
    resource in ToolGroup::"memory_customer" ||
    resource in ToolGroup::"memory_graph" ||
    resource in ToolGroup::"memory_bank_knowledge" ||
    resource in ToolGroup::"memory_analyst_prefs"
  )
}
unless { action == Action::"read" };

// Tainted sessions send nothing to the screening vendor either (taint-no-external keys on
// "external"; vendor_screen is tagged "vendor" because its argument is an in-case alias). So a
// session screens at most once, before it reads untrusted text (Rule of Two).
@id("taint-no-vendor")
@reason("this session has read untrusted text, so it may not send anything to the outside screening vendor")
forbid (principal, action, resource)
when { context.session.tainted && resource.tags.contains("vendor") };

// No low priority after untrusted text. The orchestrator's low-priority gate (holder
// case_lead:low-priority) starts its session tainted when any agent session of the span read
// untrusted text (--session-taint upstream): a planted memo that steers the lead toward low
// priority cannot also lower the case's place in the queue (OWASP ASI01). The Python fail-safe
// (orchestrator.recommend) keeps its own copy.
@id("taint-no-low-priority")
@reason("an agent in this case read untrusted text, so the case cannot be marked low priority")
forbid (principal, action, resource)
when {
  context.session.tainted &&
  (action == Action::"recommend_low_priority" || resource in ToolGroup::"recommendation")
};
