// No PII to outside tools. Tools tagged "external" (web search, news fetch) send their
// arguments to third parties. Customer identifiers (account numbers, emails, long digit strings)
// must never leave the bank this way: it breaches customer confidentiality and can reveal that
// the bank is investigating someone. The gateway sets args_contain_pii with a simple detector.
@id("no-pii-to-external")
@reason("the arguments look like they contain customer data (account id, long number or email) and this tool sends them outside the bank")
forbid (principal, action, resource)
when { resource.tags.contains("external") && context.args_contain_pii };
