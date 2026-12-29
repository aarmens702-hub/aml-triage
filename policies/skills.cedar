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
