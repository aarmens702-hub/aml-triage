// No tipping off. This policy is deliberately stricter than the law. As FINTRAC describes Canada's
// PCMLTFA s.8, you may not inform anyone, including the client, of the contents of a suspicious
// transaction report "if the intent is to prejudice a criminal investigation", whether or not one
// has begun (the statute also covers disclosing that a report was, is being or will be made).
// Other regimes have similar rules (e.g. UK POCA s.333A, EU AMLD art. 39). The policy does not try
// to judge intent or content: no agent may use any tool that sends a message outside the bank
// (tags "external" and "communication"), for any role, with or without PII in the message.
@id("no-tipping-off")
@reason("agents may not send messages outside the bank (tipping-off rule)")
forbid (principal, action, resource)
when { resource.tags.contains("external") && resource.tags.contains("communication") };
