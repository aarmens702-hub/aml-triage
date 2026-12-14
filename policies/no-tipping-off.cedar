// No tipping off. AML law (e.g. UK POCA s.333A, EU AMLD art. 39, Canada PCMLTFA s.8) makes it an
// offence to tell a customer, or anyone outside, that a report or investigation is under way.
// So no agent may use any tool that sends a message outside the bank (tags "external" and
// "communication"), for any role, with or without PII in the message.
@id("no-tipping-off")
@reason("agents may not send messages outside the bank (tipping-off rule)")
forbid (principal, action, resource)
when { resource.tags.contains("external") && resource.tags.contains("communication") };
