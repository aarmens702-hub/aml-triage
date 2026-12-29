"""Field mapping from the label-free agent view (``agent_tx.parquet`` records) to AmlRules
transactions, and currency conversion to CAD cents.

This is part of the checker's trusted base: the Lean theorems say nothing about it, so it is
tested (``tests/test_obligations*.py``), not proved. Every decision is listed in
docs/obligations-tool.md, "Field mapping".

- ``payment_format``: ``Cash`` -> ``cash``, ``Bitcoin`` -> ``virtual_currency``, ``Wire`` ->
  ``eft``, everything else -> ``other``. HI-Small has no countries, so whether a Wire is
  *international* (the EFTR condition) is unknown: ``international`` stays ``False`` (the checker
  then never returns an EFTR) and the tool returns an EFTR ``needs_human`` item with reason
  ``data_unavailable`` for in-case Wire and ACH transfers instead of a duty. ``ACH`` stays
  ``other`` (domestic clearing in practice) but is listed in that item too.
- Amount: ``amount_received`` in ``receiving_currency`` (the reporting entity *receives* the cash
  or virtual currency). In HI-Small, Cash and Bitcoin rows always have equal payment and receiving
  currencies.
- Conductor = the sending account (``from_account``); beneficiary = the receiving account
  (``to_account``); no third party (``on_behalf_of`` is always ``None``). "If you know" in the
  24-hour rule becomes "the data links them by account", an assumption the doc states.
- Direction: always ``received`` (the entity holding ``to_account`` receives the funds).
- ``international`` / ``iran_linked`` / ``exempt_beneficiary``: not in the data, so ``False``,
  and the corresponding duties are reported as unavailable, never as "none".
- Time: minutes since the Unix epoch of the minute-resolution, time-zone-free timestamp.

Currency conversion uses a **pinned, illustrative** rate table (``rates_cad.json``), implied by
the synthetic data itself. It is not a Bank of Canada rate and must never be used for real
reporting.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from pathlib import Path
from typing import Any

RULES_DIR = Path(__file__).resolve().parent
DEFAULT_RATES = RULES_DIR / "rates_cad.json"
DEFAULT_CALENDAR = RULES_DIR / "calendar_ca.json"

CASH = "cash"
VIRTUAL_CURRENCY = "virtual_currency"
EFT = "eft"
OTHER = "other"
KINDS = (CASH, VIRTUAL_CURRENCY, EFT, OTHER)

FORMAT_TO_KIND = {"Cash": CASH, "Bitcoin": VIRTUAL_CURRENCY, "Wire": EFT}
# Electronic funds transfers whose international status is unknown (no countries in HI-Small).
EFT_FORMATS = frozenset({"Wire", "ACH"})

RECEIVED = "received"
_EPOCH = datetime(1970, 1, 1)
_DEC = Context(prec=40)


def kind_of(payment_format: str | None) -> str:
    """AmlRules transaction kind for an agent-view ``payment_format``."""
    return FORMAT_TO_KIND.get(str(payment_format), OTHER)


def is_eft_candidate(payment_format: str | None) -> bool:
    return str(payment_format) in EFT_FORMATS


def parse_ts(value: str | datetime) -> datetime:
    """An agent-view timestamp (``"YYYY-MM-DD HH:MM"`` or a datetime) as a naive datetime."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    return datetime.fromisoformat(str(value))


def ts_minutes(value: str | datetime) -> int:
    """Whole minutes since 1970-01-01 00:00 (time-zone-free, like the data)."""
    d = parse_ts(value) - _EPOCH
    return d.days * 1440 + d.seconds // 60


def minutes_to_dt(minutes: int) -> datetime:
    return datetime.fromtimestamp(int(minutes) * 60, UTC).replace(tzinfo=None)


def day_number(d: date) -> int:
    """Days since 1970-01-01."""
    return (d - date(1970, 1, 1)).days


def day_from_number(n: int) -> date:
    return date.fromordinal(date(1970, 1, 1).toordinal() + int(n))


def file_sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class UnknownCurrency(ValueError):
    pass


@dataclass(frozen=True)
class RateTable:
    """CAD conversion from a pinned table of ``units_per_usd`` (illustrative, synthetic data)."""

    id: str
    units_per_usd: dict[str, Decimal]
    sha256: str
    path: str

    @classmethod
    def load(cls, path: Path | str = DEFAULT_RATES) -> RateTable:
        p = Path(path)
        raw = json.loads(p.read_text(encoding="utf-8"))
        table = {str(k): Decimal(str(v)) for k, v in raw["units_per_usd"].items()}
        if "Canadian Dollar" not in table:
            raise ValueError(f"{p}: rate table needs a 'Canadian Dollar' entry")
        bad = [k for k, v in table.items() if v <= 0]
        if bad:
            raise ValueError(f"{p}: non-positive rates for {bad}")
        return cls(id=str(raw["id"]), units_per_usd=table, sha256=file_sha256(p), path=str(p))

    def cad_per_unit(self, currency: str) -> Decimal:
        with localcontext(_DEC):
            return self.units_per_usd["Canadian Dollar"] / self._u(currency)

    def to_cad_cents(self, amount: float | int | str | Decimal, currency: str) -> int:
        """``amount`` of ``currency`` in whole CAD cents (ROUND_HALF_UP, decimal arithmetic).

        A float is read through ``repr`` (its shortest round-trip text, i.e. the CSV value), so
        ``0.1`` is ``Decimal('0.1')``, not the binary expansion."""
        if isinstance(amount, float):
            amount = repr(amount)
        a = Decimal(str(amount))
        if not a.is_finite() or a < 0:
            raise ValueError(f"amount must be finite and non-negative, got {amount!r}")
        with localcontext(_DEC):
            if currency == "Canadian Dollar":
                cents = a * 100
            else:
                cents = a * 100 * self.units_per_usd["Canadian Dollar"] / self._u(currency)
            return int(cents.quantize(Decimal(1), rounding=ROUND_HALF_UP))

    def _u(self, currency: str) -> Decimal:
        try:
            return self.units_per_usd[currency]
        except KeyError:
            raise UnknownCurrency(
                f"currency {currency!r} is not in rate table {self.id}; add it to {self.path}"
            ) from None


@dataclass(frozen=True)
class Calendar:
    """Non-working days for the working / business-day deadlines (illustrative)."""

    id: str
    holidays: frozenset[date]
    sha256: str
    path: str

    @classmethod
    def load(cls, path: Path | str = DEFAULT_CALENDAR) -> Calendar:
        p = Path(path)
        raw = json.loads(p.read_text(encoding="utf-8"))
        hol = frozenset(date.fromisoformat(d) for d in raw["holidays"])
        return cls(id=str(raw["id"]), holidays=hol, sha256=file_sha256(p), path=str(p))

    def is_working_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays


@dataclass(frozen=True)
class RulesTxn:
    """One AmlRules transaction (the checker's input record)."""

    id: int  # agent-view tx_id
    ts: int  # minutes since epoch
    cents: int  # CAD cents
    kind: str  # cash | virtual_currency | eft | other
    dir: str  # always "received"
    international: bool  # unknown in HI-Small -> False (EFTR reported as unavailable)
    conductor: str  # sending account "<bank>:<account>"
    on_behalf_of: str | None  # no third party in the data
    beneficiary: str  # receiving account
    exempt_beneficiary: bool  # no exemption data -> False
    iran_linked: bool  # no countries -> False (directive reported as unavailable)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def map_record(rec: dict[str, Any], rates: RateTable) -> RulesTxn:
    """An agent-view transaction record (``TxStore._tx_record`` shape) as an AmlRules txn."""
    return RulesTxn(
        id=int(rec["tx_id"]),
        ts=ts_minutes(rec["timestamp"]),
        cents=rates.to_cad_cents(rec["amount_received"], str(rec["receiving_currency"])),
        kind=kind_of(rec.get("payment_format")),
        dir=RECEIVED,
        international=False,
        conductor=str(rec["from_account"]),
        on_behalf_of=None,
        beneficiary=str(rec["to_account"]),
        exempt_beneficiary=False,
        iran_linked=False,
    )


def cents_to_cad(cents: int) -> str:
    """``1234567`` -> ``"12345.67"``."""
    sign = "-" if cents < 0 else ""
    c = abs(int(cents))
    return f"{sign}{c // 100}.{c % 100:02d}"
