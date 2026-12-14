// Case scope (need-to-know). An investigator may look only at the accounts in the alert's case.
// Browsing unrelated customers' records is a privacy breach even inside the bank, so every
// account a call names (account, counterparty, ...) must be in the case's account set.
@id("case-scope")
@reason("the call names an account outside this case's account set")
forbid (principal, action, resource)
unless { context.case.accounts.containsAll(context.accounts) };
