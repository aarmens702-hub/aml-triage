// Draft-only. Agents gather evidence and draft; a human analyst decides. Closing an alert,
// filing a suspicious transaction report (STR/SAR) or sending anything outside the bank are
// decisions that regulators expect a named person to make and sign, so no agent may take them,
// whatever its role or token says.
@id("draft-only")
@reason("agents only draft: closing alerts, filing reports and external sends are for a human analyst")
forbid (
  principal,
  action in [Action::"close_alert", Action::"file_report", Action::"send_external"],
  resource
);
