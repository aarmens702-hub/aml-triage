"""Calls the compiled Lean ``AmlRules`` checker (``lake exe amlrules``) over JSON stdin/stdout.

Interface: docs/fintrac-rules.md, "JSON interface" (agent D). One JSON case in, one JSON object
out; exit code 0 on success, 1 on bad input with ``{"error": ...}`` on stdout.

This module only builds the input, runs the binary and **checks the certificates** in its output
(every obligation's ``total_cents`` is the sum of its transactions, every id was in the input, the
window holds every transaction, thresholds hold). It never computes an obligation itself: the
pure-Python reference implementation lives in the tests and is never imported here.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aml_triage.rules.mapping import RulesTxn, file_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CHECKER = REPO_ROOT / "lean" / ".lake" / "build" / "bin" / "amlrules"
CHECKER_ENV = "AML_RULES_CHECKER"
BUILD_HINT = "build it with: cd lean && nice -n 10 ~/.elan/bin/lake build amlrules"

THRESHOLD_CENTS = 1_000_000  # $10,000.00, "or more"
WINDOW_MINUTES = 1440
THRESHOLD_DUTIES = frozenset({"LCTR", "LVCTR", "EFTR"})
DUTIES = THRESHOLD_DUTIES | {"IRAN_DIRECTIVE"}


class CheckerError(RuntimeError):
    """The checker is missing, failed, or returned output that fails its certificate check."""


class CheckerNotBuilt(CheckerError):
    pass


def default_checker_path() -> Path:
    env = os.environ.get(CHECKER_ENV)
    return Path(env) if env else DEFAULT_CHECKER


@dataclass(frozen=True)
class CheckerConfig:
    window_start_minute: int = 0  # entity policy: 0 = windows run 00:00 to 23:59
    holidays: tuple[int, ...] = ()  # day numbers
    weekends_non_working: bool = True

    def to_json(self) -> dict[str, Any]:
        return {
            "window_start_minute": int(self.window_start_minute),
            "holidays": sorted(int(h) for h in self.holidays),
            "weekends_non_working": bool(self.weekends_non_working),
        }


def txn_to_input(t: RulesTxn) -> dict[str, Any]:
    """One mapped transaction in the checker's input shape (ids are strings there)."""
    return {
        "id": str(t.id),
        "ts_minute": int(t.ts),
        "amount_cents": int(t.cents),
        "kind": t.kind,
        "conductor": t.conductor,
        "beneficiary": t.beneficiary,
        "on_behalf_of": t.on_behalf_of,
        "international": bool(t.international),
        "eft_intermediary": False,
        "from_financial_entity_or_public_body": False,
        "exempt_beneficiary": bool(t.exempt_beneficiary),
        "directive_country": "IR" if t.iran_linked else None,
    }


def build_input(txns: Iterable[RulesTxn], cfg: CheckerConfig) -> dict[str, Any]:
    rows = sorted((txn_to_input(t) for t in txns), key=lambda r: (r["ts_minute"], int(r["id"])))
    return {"config": cfg.to_json(), "transactions": rows}


def input_sha256(payload: dict[str, Any]) -> str:
    """Hash of the canonical input (transactions sorted by id, keys sorted): the checker's output
    depends only on the multiset of transactions, so this identifies the question asked."""
    canon = {
        "config": payload["config"],
        "transactions": sorted(payload["transactions"], key=lambda r: str(r["id"])),
    }
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


@dataclass
class CheckerRun:
    output: dict[str, Any]
    input_sha256: str
    checker: str
    checker_sha256: str
    ms: float = 0.0
    warnings: list[str] = field(default_factory=list)


def run_checker(
    payload: dict[str, Any], checker: Path | str | None = None, timeout: float = 60.0
) -> CheckerRun:
    """Run the binary on ``payload`` and return its certificate-checked output."""
    import time

    path = Path(checker) if checker else default_checker_path()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise CheckerNotBuilt(
            f"AmlRules checker not found or not executable at {path}; {BUILD_HINT} "
            f"(or point --checker / ${CHECKER_ENV} at the binary)"
        )
    data = json.dumps(payload, separators=(",", ":")).encode()
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(path)], input=data, capture_output=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise CheckerError(f"AmlRules checker timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise CheckerError(f"AmlRules checker at {path} could not run: {exc}") from exc
    ms = round((time.perf_counter() - t0) * 1000, 1)
    try:
        out = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        err = proc.stderr.decode("utf-8", "replace").strip()[:500]
        raise CheckerError(
            f"AmlRules checker exited {proc.returncode} without JSON output: {err}"
        ) from exc
    if proc.returncode != 0 or not isinstance(out, dict) or "error" in out:
        msg = out.get("error") if isinstance(out, dict) else out
        raise CheckerError(f"AmlRules checker rejected the input (exit {proc.returncode}): {msg}")
    verify_certificates(payload, out)
    return CheckerRun(
        output=out,
        input_sha256=input_sha256(payload),
        checker=str(path),
        checker_sha256=file_sha256(path),
        ms=ms,
    )


def verify_certificates(payload: dict[str, Any], out: dict[str, Any]) -> None:
    """Re-check what each obligation claims, independently of the Lean code.

    This is the Python citation check from the design (research brief B3): it re-adds sums and
    re-checks ids and windows. It cannot show that nothing was *missed*; that is theorem 2's job.
    """
    by_id = {str(t["id"]): t for t in payload["transactions"]}
    obligations = out.get("obligations")
    needs = out.get("needs_human")
    if not isinstance(obligations, list) or not isinstance(needs, list):
        raise CheckerError("AmlRules output lacks 'obligations' / 'needs_human' lists")
    seen_ids: set[str] = set()
    for ob in obligations:
        oid = ob.get("id")
        duty = ob.get("duty")
        ids = [str(i) for i in ob.get("transaction_ids") or []]
        if duty not in DUTIES:
            raise CheckerError(f"obligation {oid}: unknown duty {duty!r}")
        if not ids:
            raise CheckerError(f"obligation {oid}: no transactions")
        if oid in seen_ids:
            raise CheckerError(f"obligation id {oid} appears twice")
        seen_ids.add(oid)
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise CheckerError(f"obligation {oid}: transactions {missing} were not in the input")
        if len(set(ids)) != len(ids):
            raise CheckerError(f"obligation {oid}: repeated transaction ids")
        total = sum(int(by_id[i]["amount_cents"]) for i in ids)
        if total != ob.get("total_cents"):
            raise CheckerError(
                f"obligation {oid}: total_cents {ob.get('total_cents')} != re-added {total}"
            )
        if duty in THRESHOLD_DUTIES:
            if total < THRESHOLD_CENTS:
                raise CheckerError(f"obligation {oid}: total {total} below the $10,000 threshold")
            w = ob.get("window") or {}
            start, end = w.get("start_minute"), w.get("end_minute")
            if not isinstance(start, int) or end != start + WINDOW_MINUTES:
                raise CheckerError(f"obligation {oid}: window is not a 24-hour window: {w}")
            wsm = int(payload["config"]["window_start_minute"]) % WINDOW_MINUTES
            if start % WINDOW_MINUTES != wsm:
                raise CheckerError(f"obligation {oid}: window does not start at the policy minute")
            outside = [i for i in ids if not start <= int(by_id[i]["ts_minute"]) < end]
            if outside:
                raise CheckerError(f"obligation {oid}: transactions {outside} outside its window")
            kinds = {by_id[i]["kind"] for i in ids}
            want = {"LCTR": "cash", "LVCTR": "virtual_currency", "EFTR": "eft"}[duty]
            if kinds != {want}:
                raise CheckerError(f"obligation {oid}: {duty} over kinds {sorted(kinds)}")
    for item in needs:
        ids = [str(i) for i in item.get("transaction_ids") or []]
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise CheckerError(f"needs_human {item.get('kind')}: unknown transactions {missing}")
        total = item.get("total_cents")
        if total is not None and total != sum(int(by_id[i]["amount_cents"]) for i in ids):
            raise CheckerError(f"needs_human {item.get('kind')}: total_cents does not re-add")
