// Read-only tokens. A capability token can be narrowed to read-only at a hand-off; such an agent
// may call read tools only, never one that writes, even a draft.
@id("read-only-token")
@reason("this agent's token is read-only")
forbid (principal, action, resource)
when { principal.read_only }
unless { action == Action::"read" };
