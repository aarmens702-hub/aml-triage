"""Core security plumbing for the investigation assistant (Mailo v2, phase 1).

- `identity`: per-agent identities and per-hop attenuating Biscuit capability tokens.
- `audit`: tamper-evident, hash-chained JSONL audit log.
- `tracing`: OpenTelemetry tracing to a local JSONL file.

See docs/core-identity-audit.md.
"""
