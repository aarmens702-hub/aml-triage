"""Tamper-evident, hash-chained audit log (append-only JSONL).

Each line is one JSON record:

    {"seq": 1, "ts": "...Z", "prev_hash": "<64 hex>", ...event fields..., "hash": "<64 hex>"}

`hash = sha256(canonical_json(record without "hash"))`, and `prev_hash` is the previous record's
`hash` (64 zeros for the first record). Canonical JSON = sorted keys, no spaces, UTF-8. Editing,
deleting, reordering or inserting a line breaks the chain, and `verify` reports the first bad
sequence number. Cutting lines off the *end* leaves a valid shorter chain; to catch that, keep the
head hash somewhere else (`AuditLog.head()`) and pass it to `verify(expected_head=...)`.

Writes are serialised with an exclusive `fcntl.flock` on the log file, so several processes can
share one log; each append reads the current tail under the lock, writes one line, and fsyncs.

Gateway tool-call events (store digests, never raw arguments or results, which may hold PII):

    {"type": "tool_call", "case_id": str, "agent_id": str, "chain": [str, ...], "tool": str,
     "args_digest": "sha256:<hex>", "decision": "allow" | "deny",
     "policy_reasons": [str, ...], "result_digest": "sha256:<hex>" | null}

`tool_call_event` builds and checks one. Plain SHA-256 over a low-entropy value (an account id)
can be brute-forced, so `digest(obj, key=...)` uses HMAC-SHA256 when given a key. The gateway CLI
always uses a key: `load_or_create_digest_key()` reads `data/keys/audit_digest.key`, creating it
(32 random bytes, hex, mode 0600) on first use.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_DIGEST_KEY_PATH",
    "GENESIS_HASH",
    "RESERVED_KEYS",
    "AuditError",
    "AuditLog",
    "VerifyResult",
    "canonical_json",
    "digest",
    "load_or_create_digest_key",
    "record_hash",
    "tool_call_event",
    "verify",
]

GENESIS_HASH = "0" * 64
DEFAULT_DIGEST_KEY_PATH = Path(__file__).resolve().parents[3] / "data" / "keys" / "audit_digest.key"
RESERVED_KEYS = frozenset({"seq", "ts", "prev_hash", "hash"})
_TAIL_CHUNK = 64 * 1024


class AuditError(Exception):
    """The log cannot be appended to safely (e.g. its last line is corrupt)."""


@dataclass(frozen=True)
class VerifyResult:
    """`n` = number of records that verified before the first break (all of them if ok).
    `first_bad_seq` = the sequence number expected at the first bad line (its 1-based line
    number), or None if ok."""

    ok: bool
    n: int
    first_bad_seq: int | None
    reason: str | None


def canonical_json(obj: Any) -> str:
    """Deterministic JSON: sorted keys, compact separators, no NaN/Infinity, UTF-8 text."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def record_hash(record: Mapping[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def digest(obj: Any, *, key: bytes | None = None) -> str:
    """`sha256:<hex>` of the canonical JSON of `obj`; `hmac-sha256:<hex>` if `key` is given."""
    data = canonical_json(obj).encode("utf-8")
    if key is None:
        return "sha256:" + hashlib.sha256(data).hexdigest()
    return "hmac-sha256:" + hmac.new(key, data, hashlib.sha256).hexdigest()


def load_or_create_digest_key(path: Path | str | None = None) -> bytes:
    """The HMAC key for audit digests at `path` (default `data/keys/audit_digest.key`).

    Created on first use as 64 hex characters (32 random bytes) with mode 0600; the key is the
    file's stripped bytes, the same as `--digest-key-file` reads. Raises AuditError if the file
    exists but is empty or readable by group/others."""
    path = Path(path) if path is not None else DEFAULT_DIGEST_KEY_PATH
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process created it first
            pass
        else:
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32) + "\n")
                f.flush()
                os.fsync(f.fileno())
    if path.stat().st_mode & 0o077:
        raise AuditError(f"{path} must be private (chmod 600)")
    key = path.read_bytes().strip()
    if not key:
        raise AuditError(f"{path} is empty")
    return key


def tool_call_event(
    *,
    case_id: str,
    agent_id: str,
    chain: Iterable[str],
    tool: str,
    args: Any,
    decision: str,
    policy_reasons: Iterable[str] = (),
    result: Any = None,
    digest_key: bytes | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a gateway `tool_call` event. Raw `args` / `result` are digested, not stored.
    Pass `result=None` for a denied call (result_digest is then null)."""
    if decision not in ("allow", "deny"):
        raise ValueError(f"decision must be 'allow' or 'deny', not {decision!r}")
    clash = (RESERVED_KEYS | {"type"}) & extra.keys()
    if clash:
        raise ValueError(f"reserved keys in extra: {sorted(clash)}")
    return {
        "type": "tool_call",
        "case_id": case_id,
        "agent_id": agent_id,
        "chain": list(chain),
        "tool": tool,
        "args_digest": digest(args, key=digest_key),
        "decision": decision,
        "policy_reasons": list(policy_reasons),
        "result_digest": None if result is None else digest(result, key=digest_key),
        **extra,
    }


def _durable_sync(fd: int) -> None:
    """F_FULLFSYNC if available (on macOS plain fsync skips the drive cache), else fsync."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:  # some filesystems do not support it
            pass
    os.fsync(fd)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _last_line(f) -> bytes | None:
    """The last non-empty line of an open binary file (read backwards in chunks)."""
    f.seek(0, os.SEEK_END)
    end = f.tell()
    if end == 0:
        return None
    buf = b""
    pos = end
    while pos > 0:
        step = min(_TAIL_CHUNK, pos)
        pos -= step
        f.seek(pos)
        buf = f.read(step) + buf
        stripped = buf.rstrip(b"\n")
        if b"\n" in stripped:
            return stripped.rsplit(b"\n", 1)[1]
    stripped = buf.rstrip(b"\n")
    return stripped or None


class AuditLog:
    """Append-only, hash-chained JSONL log at `path` (parent directories are created)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.close(fd)
            dfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

    def append(self, event: Mapping[str, Any]) -> str:
        """Append one event; returns its hash. Adds `seq`, `ts`, `prev_hash` and `hash`."""
        if not isinstance(event, Mapping):
            raise TypeError("event must be a mapping")
        clash = RESERVED_KEYS & event.keys()
        if clash:
            raise ValueError(f"event uses reserved keys: {sorted(clash)}")
        with open(self.path, "a+b") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                seq, prev = self._tail(f)
                record: dict[str, Any] = {
                    **event,
                    "seq": seq + 1,
                    "ts": _now_iso(),
                    "prev_hash": prev,
                }
                record["hash"] = record_hash(record)  # also rejects non-JSON values
                line = canonical_json(record).encode("utf-8") + b"\n"
                f.seek(0, os.SEEK_END)
                f.write(line)
                f.flush()
                _durable_sync(f.fileno())
                return record["hash"]
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def head(self) -> tuple[int, str]:
        """(seq, hash) of the last record, or (0, GENESIS_HASH) for an empty log. Publish or
        store this elsewhere to detect truncation later."""
        with open(self.path, "rb") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                return self._tail(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def verify(self, *, expected_head: str | None = None) -> VerifyResult:
        return verify(self.path, expected_head=expected_head)

    def _tail(self, f) -> tuple[int, str]:
        line = _last_line(f)
        if line is None:
            return 0, GENESIS_HASH
        try:
            rec = json.loads(line)
            seq, h = int(rec["seq"]), str(rec["hash"])
        except (ValueError, KeyError, TypeError) as e:
            raise AuditError(f"last line of {self.path} is corrupt; refusing to append") from e
        if record_hash(rec) != h:
            raise AuditError(f"last record of {self.path} fails its hash; refusing to append")
        return seq, h


def verify(path: Path | str, *, expected_head: str | None = None) -> VerifyResult:
    """Check every record's hash, sequence number and link to the previous record.

    Detects edited, deleted, reordered and inserted lines (and a torn last line). With
    `expected_head`, also detects lines cut off the end."""
    prev = GENESIS_HASH
    n = 0
    with open(path, "rb") as f:
        for lineno, raw in enumerate(f, start=1):
            if not raw.endswith(b"\n"):
                return VerifyResult(False, n, lineno, "torn last line (no newline)")
            try:
                rec = json.loads(raw)
            except ValueError:
                return VerifyResult(False, n, lineno, "line is not valid JSON")
            if not isinstance(rec, dict) or not RESERVED_KEYS <= rec.keys():
                return VerifyResult(False, n, lineno, "record lacks seq/ts/prev_hash/hash")
            if record_hash(rec) != rec["hash"]:
                return VerifyResult(False, n, lineno, "hash mismatch (record edited)")
            if rec["seq"] != lineno:
                return VerifyResult(
                    False, n, lineno, f"seq {rec['seq']} != {lineno} (deleted/reordered/inserted)"
                )
            if rec["prev_hash"] != prev:
                return VerifyResult(False, n, lineno, "prev_hash does not link to previous record")
            prev = rec["hash"]
            n += 1
    if expected_head is not None and prev != expected_head:
        return VerifyResult(False, n, n + 1, "head hash differs from expected (truncated?)")
    return VerifyResult(True, n, None, None)
