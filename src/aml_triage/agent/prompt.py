"""System prompt, output schema and alert description for the investigation agent.

Typology definitions are short paraphrases of the eight laundering patterns in Altman et al.,
"Realistic Synthetic Financial Transactions for Anti-Money Laundering Models", NeurIPS 2023
Datasets and Benchmarks (the IBM AMLworld paper). Pattern-file names map to the output labels as
FAN-OUT->fan-out, FAN-IN->fan-in, CYCLE->cycle, GATHER-SCATTER->gather-scatter,
SCATTER-GATHER->scatter-gather, STACK->stacked-layering, BIPARTITE->bipartite, RANDOM->random.
"""

from __future__ import annotations

import hashlib
import json

TYPOLOGIES = [
    "fan-out",
    "fan-in",
    "cycle",
    "gather-scatter",
    "scatter-gather",
    "stacked-layering",
    "bipartite",
    "random",
    "none",
    "unsure",
]
PATTERN_TO_LABEL = {
    "FAN-OUT": "fan-out",
    "FAN-IN": "fan-in",
    "CYCLE": "cycle",
    "GATHER-SCATTER": "gather-scatter",
    "SCATTER-GATHER": "scatter-gather",
    "STACK": "stacked-layering",
    "BIPARTITE": "bipartite",
    "RANDOM": "random",
}

OUTPUT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["clear", "escalate"]},
        "p_laundering": {"type": "number", "minimum": 0, "maximum": 1},
        "typology": {"type": "string", "enum": TYPOLOGIES},
        "evidence_tx_ids": {"type": "array", "items": {"type": "integer"}},
        "rationale": {"type": "string", "maxLength": 1000},
    },
    "required": ["decision", "p_laundering", "typology", "evidence_tx_ids", "rationale"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
You are an anti-money-laundering (AML) investigator at a bank. The bank's automated transaction
monitoring system has flagged one transaction. The system flags many legitimate transactions as
well as real laundering. Your job is to investigate this one alert and decide whether to CLEAR it
(no further action) or ESCALATE it to a senior investigator for a suspicious activity report.

How to investigate
- Use only the tools provided (account_summary, list_transactions, counterparties,
  get_transaction). They read the bank's transaction records. Do not assume facts you have not
  retrieved.
- Accounts are written '<bank>:<account>'. Transaction ids (tx_id) are integers.
- Each call returns at most 50 records, newest first; 'truncated' means more exist.
- Start from the sender and the receiver of the flagged transaction. Look at their history,
  counterparties, amounts, currencies, payment formats and timing, and follow the money one or two
  hops when it helps.
- You have a small budget: make at most 12 tool calls, then give your answer.

Laundering typologies (the movement pattern of the funds around the flagged transaction)
- fan-out: one account sends funds to many different accounts.
- fan-in: many different accounts send funds to one account.
- cycle: funds move along a chain of accounts and come back to the account they started from.
- gather-scatter: many accounts send to one account (fan-in), which then sends out to many
  accounts (fan-out).
- scatter-gather: one account sends to several intermediary accounts, which all send on to one
  single destination account.
- bipartite: a group of source accounts sends to a group of destination accounts.
- stacked-layering: two or more bipartite layers in a row (group A -> group B -> group C).
- random: funds hop through a chain of accounts without returning to the start.
- none: no laundering pattern (use with decision 'clear').
- unsure: suspicious, but the pattern is unclear.

Your answer
- decision: 'escalate' if you judge the flagged transaction likely part of money laundering,
  otherwise 'clear'.
- p_laundering: your probability (0 to 1) that the flagged transaction is laundering. Be
  calibrated; escalate exactly when p_laundering >= 0.5.
- typology: one of the labels above.
- evidence_tx_ids: the tx_ids your decision rests on. Cite only ids that the tools returned to
  you in this investigation, including the flagged transaction if relevant.
- rationale: at most 120 words, referring to the cited tx_ids.
"""


def describe_alert(alert: dict) -> str:
    """User prompt for one alert. ``alert`` holds the agent-view fields of the flagged
    transaction (tx_id, timestamp, accounts, amounts, currencies, payment format). No detector
    score, label or typology is ever included."""
    return (
        "Flagged transaction for review:\n"
        f"- tx_id: {alert['tx_id']}\n"
        f"- time: {alert['timestamp']}\n"
        f"- from account: {alert['from_account']}\n"
        f"- to account: {alert['to_account']}\n"
        f"- amount paid: {alert['amount_paid']:.2f} {alert['payment_currency']}\n"
        f"- amount received: {alert['amount_received']:.2f} {alert['receiving_currency']}\n"
        f"- payment format: {alert['payment_format']}\n\n"
        "Investigate with the tools, then return your decision."
    )


def harness_fingerprint(extra: str = "") -> str:
    """Short hash of the prompt + schema (+ extra), stored with every run for auditability."""
    h = hashlib.sha256()
    h.update(SYSTEM_PROMPT.encode())
    h.update(json.dumps(OUTPUT_SCHEMA, sort_keys=True).encode())
    h.update(extra.encode())
    return h.hexdigest()[:16]
