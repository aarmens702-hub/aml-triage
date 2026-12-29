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

**Per-case digest keys** (docs/security-review.md, finding 9). With one key for every case, equal
arguments give equal digests in different cases, so whoever holds the logs (but not the key) can
still tell which cases queried the same account. `case_digest_key(master, case_id)` derives a
separate key per case with HKDF-SHA256 (RFC 5869), and `tool_call_event(..., per_case_digest=True)`
uses it and records `"digest_scheme": CASE_DIGEST_SCHEME` in the event. Events without
`digest_scheme` were digested with the master key itself. With a per-case random salt
(`load_or_create_case_salt`), deleting the salt at the end of retention (`erase_case_salt`)
makes that case's digests unrecoverable even to the master-key holder, while the hash chain
still verifies.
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
from urllib.parse import quote

__all__ = [
    "CASE_DIGEST_SCHEME",
    "CASE_DIGEST_SCHEME_SALTED",
    "DEFAULT_DIGEST_KEY_PATH",
    "GENESIS_HASH",
    "RESERVED_KEYS",
    "AuditError",
    "AuditLog",
    "VerifyResult",
    "canonical_json",
    "case_digest_key",
    "digest",
    "erase_case_salt",
    "hkdf_sha256",
    "key_registered_event",
    "load_or_create_case_salt",
    "load_or_create_digest_key",
    "revocation_event",
    "record_hash",
    "tool_call_event",
    "verify",
]

GENESIS_HASH = "0" * 64
DEFAULT_DIGEST_KEY_PATH = Path(__file__).resolve().parents[3] / "data" / "keys" / "audit_digest.key"
RESERVED_KEYS = frozenset({"seq", "ts", "prev_hash", "hash"})
# `digest_scheme` values: per-case HKDF key (no salt), and per-case HKDF key with a stored salt.
CASE_DIGEST_SCHEME = "hkdf-sha256-case-v1"
CASE_DIGEST_SCHEME_SALTED = "hkdf-sha256-case-salted-v1"
_HKDF_SALT = b"aml-triage/audit-digest/v1"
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


def hkdf_sha256(ikm: bytes, *, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-SHA256 (RFC 5869): extract with `salt`, expand with `info` to `length` bytes."""
    if not ikm:
        raise ValueError("empty input key material")
    if not 0 < length <= 255 * 32:
        raise ValueError("bad HKDF output length")
    prk = hmac.new(salt or b"\0" * 32, ikm, hashlib.sha256).digest()
    out, block = b"", b""
    for i in range(1, -(-length // 32) + 1):
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out += block
    return out[:length]


def case_digest_key(master: bytes, case_id: str, *, salt: bytes | None = None) -> bytes:
    """The audit digest key of one case: HKDF-SHA256(master, salt, info="case:<case_id>").

    Different cases get unrelated keys, so equal values digest differently across cases. With
    `salt=None` the key can always be re-derived from the master key; with a per-case random
    salt (`load_or_create_case_salt`), deleting the salt erases the key (crypto-erasure)."""
    if not isinstance(case_id, str) or not case_id:
        raise ValueError("case_id must be a non-empty string")
    info = b"aml-triage audit digest; case:" + case_id.encode("utf-8")
    return hkdf_sha256(master, salt=_HKDF_SALT + (salt or b""), info=info)


def _case_salt_path(case_id: str, key_dir: Path | str | None) -> Path:
    base = Path(key_dir) if key_dir is not None else DEFAULT_DIGEST_KEY_PATH.parent
    return base / "case_salts" / (quote(case_id, safe="") + ".salt")


def load_or_create_case_salt(case_id: str, key_dir: Path | str | None = None) -> bytes:
    """A case's random 32-byte digest salt in `<key_dir>/case_salts/` (default `data/keys/`),
    kept with the keys and outside the case directory; 0600, created on first use."""
    path = _case_salt_path(case_id, key_dir)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32) + "\n")
                f.flush()
                os.fsync(f.fileno())
    if path.stat().st_mode & 0o077:
        raise AuditError(f"{path} must be private (chmod 600)")
    salt = path.read_bytes().strip()
    if not salt:
        raise AuditError(f"{path} is empty")
    return salt


def erase_case_salt(case_id: str, key_dir: Path | str | None = None) -> bool:
    """Delete a case's digest salt (end of retention). Its digests can then no longer be
    recomputed or matched; the audit chain still verifies. Returns whether a salt existed."""
    path = _case_salt_path(case_id, key_dir)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def key_registered_event(
    *,
    case_id: str,
    agent_id: str,
    public_key: str,
    run_id: str,
    role: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A `key_registered` event for an ephemeral agent key (public half only, plus a short
    fingerprint, which matches `fingerprint` in the case's agent keyring)."""
    clash = (RESERVED_KEYS | {"type"}) & extra.keys()
    if clash:
        raise ValueError(f"reserved keys in extra: {sorted(clash)}")
    return {
        "type": "key_registered",
        "case_id": case_id,
        "agent_id": agent_id,
        "run_id": run_id,
        "role": role,
        "public_key": public_key,
        "fingerprint": hashlib.sha256(public_key.encode("ascii")).hexdigest()[:16],
        **extra,
    }


def revocation_event(entry: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    """A `revocation` event mirroring one `identity.RevocationList` entry."""
    clash = (RESERVED_KEYS | {"type"}) & extra.keys()
    if clash:
        raise ValueError(f"reserved keys in extra: {sorted(clash)}")
    keep = ("kind", "case_id", "token_id", "agent_id", "at", "reason")
    return {"type": "revocation", **{k: entry[k] for k in keep if k in entry}, **extra}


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
    per_case_digest: bool = False,
    case_salt: bytes | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a gateway `tool_call` event. Raw `args` / `result` are digested, not stored.
    Pass `result=None` for a denied call (result_digest is then null).

    `per_case_digest=True` digests with `case_digest_key(digest_key, case_id, salt=case_salt)`
    instead of `digest_key` itself and adds `digest_scheme` to the event. A caller that has
    already derived the case key can instead pass it as `digest_key` with
    `digest_scheme=CASE_DIGEST_SCHEME` in `extra`."""
    if decision not in ("allow", "deny"):
        raise ValueError(f"decision must be 'allow' or 'deny', not {decision!r}")
    clash = (RESERVED_KEYS | {"type"}) & extra.keys()
    if clash:
        raise ValueError(f"reserved keys in extra: {sorted(clash)}")
    if per_case_digest:
        if digest_key is None:
            raise ValueError("per_case_digest needs the master digest_key")
        digest_key = case_digest_key(digest_key, case_id, salt=case_salt)
        extra = {
            **extra,
            "digest_scheme": CASE_DIGEST_SCHEME_SALTED if case_salt else CASE_DIGEST_SCHEME,
        }
    elif case_salt is not None:
        raise ValueError("case_salt needs per_case_digest=True")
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


def verify(
    path: Path | str, *, expected_head: str | None = None, head_seq: int | None = None
) -> VerifyResult:
    """Check every record's hash, sequence number and link to the previous record.

    Detects edited, deleted, reordered and inserted lines (and a torn last line). With
    `expected_head`, also detects lines cut off the end. With `head_seq` as well, the expected
    head is an anchor: record `head_seq` must carry it, and records appended after the anchor
    are allowed (they are verified as chain links but not covered by the anchor)."""
    prev = GENESIS_HASH
    n = 0
    anchor_hash: str | None = None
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
            if head_seq is not None and rec["seq"] == head_seq:
                anchor_hash = rec["hash"]
    if expected_head is not None and head_seq is not None:
        if anchor_hash != expected_head:
            return VerifyResult(
                False, n, min(head_seq, n + 1), "anchored head missing or changed (truncated?)"
            )
        return VerifyResult(True, n, None, None)
    if expected_head is not None and prev != expected_head:
        return VerifyResult(False, n, n + 1, "head hash differs from expected (truncated?)")
    return VerifyResult(True, n, None, None)
