// Investigation memory (agent/memory_server.py, core/memory.py). The gateway resolves each
// memory call to one ToolGroup per layer from the call's arguments (core.memory.memory_tool_spec):
// memory_case, memory_customer, memory_bank_knowledge, memory_analyst_prefs. Reads are action
// "read"; memory_write is "write_draft" (working notes, never a decision), so read-only tokens
// and draft-only still apply. case-scope applies to the customer layer through the `account`
// argument. The memory server enforces the same layer rules on its own (defence in depth).

// Case notes: the agents that build the case read this case's working notes. The verifier is
// left out on purpose: it re-checks the typology without seeing the other agents' reasoning
// (ELMI's independent-verification design), so it reads only bank knowledge.
@id("memory-case-read")
@reason("this role may read the case's working notes")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_case")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "report_writer"]
    .contains(principal.role)
};

// Case notes: the investigating agents write working notes. The report writer only drafts the
// narrative from the evidence ledger, so it adds no notes of its own.
@id("memory-case-write")
@reason("this role may write working notes for the case")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"memory_case")
when { ["case_lead", "transaction_analyst", "pattern_specialist"].contains(principal.role) };

// Customer facts (kept across cases) are personal data: only in-case accounts (case-scope, plus
// the memory server's own filter), and only for the roles that need the customer's history.
@id("memory-customer-read")
@reason("this role may read facts about the case's customers")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_customer")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "report_writer"]
    .contains(principal.role)
};

// Only the transaction analyst, who reads the records, records customer facts. A fact written
// from untrusted text is labelled untrusted by the memory layer whatever the role.
@id("memory-customer-write")
@reason("transaction analysts may record facts about the case's customers")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"memory_customer")
when { principal.role == "transaction_analyst" };

// Bank knowledge (typologies, indicators, approved lessons): every investigating role reads it.
@id("memory-bank-knowledge-read")
@reason("investigating roles may read bank knowledge (typologies and approved lessons)")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_bank_knowledge")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "report_writer", "verifier"]
    .contains(principal.role)
};

// Analyst preferences (report style, thresholds): the case lead and the report writer read them.
@id("memory-analyst-prefs-read")
@reason("the case lead and report writer may read the analyst's preferences")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_analyst_prefs")
when { ["case_lead", "report_writer"].contains(principal.role) };

// No agent writes bank knowledge. Only a person promotes a trusted, reviewed lesson into it
// (core.memory.promote, from the CLI). A poisoned "lesson" would otherwise reach every future
// case. Forbid beats any permit added later.
@id("memory-bank-knowledge-no-agent-write")
@reason("no agent may write bank knowledge; only a person can promote an approved lesson")
forbid (principal, action, resource in ToolGroup::"memory_bank_knowledge")
unless { action == Action::"read" };

// No agent writes an analyst's preferences; the analyst sets them.
@id("memory-analyst-prefs-no-agent-write")
@reason("no agent may change an analyst's preferences")
forbid (principal, action, resource in ToolGroup::"memory_analyst_prefs")
unless { action == Action::"read" };

// The news agent works in the untrusted zone (raw outside text). It never reads or writes
// memory, so it can neither plant claims in it nor learn about customers from it.
@id("memory-no-untrusted-zone")
@reason("agents in the untrusted zone may not use investigation memory")
forbid (principal, action, resource)
when {
  principal.role == "news_agent" &&
  (
    resource in ToolGroup::"memory_case" ||
    resource in ToolGroup::"memory_customer" ||
    resource in ToolGroup::"memory_bank_knowledge" ||
    resource in ToolGroup::"memory_analyst_prefs"
  )
};
