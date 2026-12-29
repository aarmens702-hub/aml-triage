// Memory v2 (docs/memory-v2.md). The gateway resolves each v2 tool to one fixed ToolGroup
// (core.memory.memory_v2_tool_spec). memory_facts uses memory_customer, so the existing
// memory-customer-read permit covers it.
// Copied from the ```cedar memory-v2 block in docs/memory-v2.md (tests/test_policy.py checks the
// two hold the same policies). Cross-case counts stay on, case lead only (Aarmen, 2026-12-29).

// Entity graph: paid edges are built by code from records, so the verifier may read them too
// (they are evidence, not another agent's reasoning). Candidates are hidden from it by the
// server (see Integration), not by policy.
@id("memory-v2-graph-read")
@reason("this role may read the entity graph built from transaction records")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_graph")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "verifier"]
    .contains(principal.role)
};

// Proposing same_owner / controls edges: stored only as untrusted candidates.
@id("memory-v2-graph-propose")
@reason("this role may propose an entity relation as an untrusted candidate")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"memory_graph")
when { ["transaction_analyst", "pattern_specialist"].contains(principal.role) };

// Cross-case aggregate (counts only). A privacy decision: only the case lead, and only counts.
@id("memory-v2-graph-crosscase")
@reason("the case lead may see how many earlier sealed cases covered an in-case account")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_graph_crosscase")
when { principal.role == "case_lead" };

// Episodes of earlier sealed cases: the lead (planning) and the pattern specialist.
@id("memory-v2-episodes-read")
@reason("this role may read redacted episodes of earlier sealed cases")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_episodes")
when { ["case_lead", "pattern_specialist"].contains(principal.role) };

// The lead writes one reflection candidate for its own case's episode (always untrusted).
@id("memory-v2-episodes-reflect")
@reason("the case lead may attach an untrusted reflection candidate to its own episode")
permit (principal, action == Action::"write_draft", resource in ToolGroup::"memory_episodes")
when { principal.role == "case_lead" };

// Reference corpus (curated FINTRAC summaries and typologies): every investigating role.
@id("memory-v2-reference-read")
@reason("investigating roles may read the curated reference corpus")
permit (principal, action == Action::"read", resource in ToolGroup::"memory_reference")
when {
  ["case_lead", "transaction_analyst", "pattern_specialist", "report_writer", "verifier"]
    .contains(principal.role)
};

// The reference corpus is never written by an agent.
@id("memory-v2-reference-no-write")
@reason("no agent may write the reference corpus")
forbid (principal, action, resource in ToolGroup::"memory_reference")
unless { action == Action::"read" };

// ELMI independence: the verifier never sees earlier cases' reasoning or outcomes.
@id("memory-v2-verifier-no-episodes")
@reason("the verifier re-checks independently and may not read episodes")
forbid (principal, action, resource)
when {
  principal.role == "verifier" &&
  (resource in ToolGroup::"memory_episodes" || resource in ToolGroup::"memory_graph_crosscase")
};

// The untrusted zone gets no v2 memory either.
@id("memory-v2-no-untrusted-zone")
@reason("agents in the untrusted zone may not use investigation memory")
forbid (principal, action, resource)
when {
  principal.role == "news_agent" &&
  (
    resource in ToolGroup::"memory_graph" ||
    resource in ToolGroup::"memory_graph_crosscase" ||
    resource in ToolGroup::"memory_episodes" ||
    resource in ToolGroup::"memory_reference"
  )
};
