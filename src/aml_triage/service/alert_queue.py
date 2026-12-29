"""The ML-ranked alert queue the workspace opens on.

Reads ``outputs/triage_scores.parquet`` (``alert_id, detector_score, reranker_score,
reranker_percentile`` plus, when present, a calibrated probability and SHAP reasons), maps each
``alert_id`` (the HI-Small ``edge_id``, a label leak) to the opaque ``tx_id`` through
``agent_tx_map.parquet``, and joins the alert's own fields from ``agent_tx.parquet``. The
``edge_id`` stays inside this object: the API only ever sees ``alert_tx``.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aml_triage.service.events import FORBIDDEN_KEYS

REPO = Path(__file__).resolve().parents[3]
DEFAULT_SCORES = REPO / "outputs" / "triage_scores.parquet"
DEFAULT_EXPLAIN = REPO / "outputs" / "triage_explain.parquet"  # optional (agent H)
DEFAULT_TX_MAP = REPO / "data" / "processed" / "agent_tx_map.parquet"
DEFAULT_TX = REPO / "data" / "processed" / "agent_tx.parquet"

CALIBRATED_COLS = (
    "p_laundering",  # agent H: isotonic-calibrated re-ranker output (not a label)
    "calibrated_probability",
    "calibrated_p",
    "p_calibrated",
    "calibrated_score",
    "probability",
)
# Same cap as the agents see (agent/triage_server.P_CAP): the isotonic top plateau is ~0.97, so
# never show 1.0 (a calibrated model output, not certainty).
P_CAP = 0.97


def _cap_p(v: float | None) -> float | None:
    return None if v is None else round(min(max(v, 0.0), P_CAP), 3)


REASON_COLS = ("reasons", "top_reasons", "shap_reasons", "reason_codes")
TX_COLS = (
    "tx_id",
    "timestamp",
    "from_bank",
    "from_account",
    "to_bank",
    "to_account",
    "amount_paid",
    "payment_currency",
    "payment_format",
)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def norm_reasons(raw: Any) -> list[dict[str, Any]]:
    """Normalise one reasons cell (list of str, list of structs, or a JSON string)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return [{"text": raw, "feature": None, "contribution": None}]
    if isinstance(raw, dict):
        raw = [raw]
    out: list[dict[str, Any]] = []
    for r in list(raw)[:5]:
        if isinstance(r, str):
            out.append({"text": r, "feature": None, "contribution": None})
            continue
        if not isinstance(r, dict):
            continue
        feat = r.get("feature") or r.get("name")
        if feat is not None and str(feat).lower() in FORBIDDEN_KEYS:
            continue
        contrib = _num(r.get("contribution", r.get("shap", r.get("value_shap"))))
        text = r.get("text") or r.get("label_text") or r.get("description")
        if not text:
            val = r.get("value")
            text = f"{feat}" + (f" = {val}" if val is not None else "")
        out.append({"text": str(text), "feature": feat, "contribution": contrib})
    return out


def _acct(bank: Any, acct: Any) -> str | None:
    if acct is None:
        return None
    return f"{bank}:{acct}" if bank is not None else str(acct)


@dataclass
class AlertQueue:
    """Ranked alerts, best first. ``items`` hold only public fields."""

    items: list[dict[str, Any]] = field(default_factory=list)
    has_calibrated: bool = False
    has_reasons: bool = False
    _edge_of: dict[int, int] = field(default_factory=dict, repr=False)
    _by_tx: dict[int, dict[str, Any]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_tx = {int(i["alert_tx"]): i for i in self.items}

    def get(self, alert_tx: int) -> dict[str, Any] | None:
        return self._by_tx.get(int(alert_tx))

    def internal_alert_id(self, alert_tx: int) -> int | None:
        """The ``edge_id`` the orchestrator needs. Never returned by the API."""
        return self._edge_of.get(int(alert_tx))

    @classmethod
    def from_rows(
        cls, rows: list[dict[str, Any]], edge_of: dict[int, int] | None = None
    ) -> AlertQueue:
        """Build from already-public rows (tests, fixtures). Rows must carry ``alert_tx``."""
        rows = sorted(rows, key=lambda r: -(r.get("reranker_score") or 0.0))
        items = []
        for i, r in enumerate(rows, start=1):
            item = {k: v for k, v in r.items() if k.lower() not in FORBIDDEN_KEYS}
            item["rank"] = i
            item["of"] = len(rows)
            item["calibrated_probability"] = _cap_p(_num(item.get("calibrated_probability")))
            item["reasons"] = norm_reasons(item.get("reasons"))
            items.append(item)
        return cls(
            items=items,
            has_calibrated=any(i.get("calibrated_probability") is not None for i in items),
            has_reasons=any(i.get("reasons") for i in items),
            _edge_of=dict(edge_of or {}),
        )

    @classmethod
    def load(
        cls,
        scores: Path | str = DEFAULT_SCORES,
        *,
        tx_map: Path | str = DEFAULT_TX_MAP,
        tx: Path | str | None = DEFAULT_TX,
        explain: Path | str | None = DEFAULT_EXPLAIN,
    ) -> AlertQueue:
        import polars as pl

        s = pl.read_parquet(scores)
        if "alert_id" not in s.columns:
            raise ValueError(f"{scores} has no alert_id column")
        if explain is not None and Path(explain).exists():
            e = pl.read_parquet(explain)
            if "alert_id" in e.columns:
                keep = [c for c in e.columns if c == "alert_id" or c not in s.columns]
                s = s.join(e.select(keep), on="alert_id", how="left")
        bad = [c for c in s.columns if c.lower() in FORBIDDEN_KEYS - {"alert_id"}]
        if bad:
            raise ValueError(f"{scores} carries label columns {bad}; refusing to serve it")
        ids = s["alert_id"].to_list()
        m = (
            pl.scan_parquet(tx_map)
            .filter(pl.col("edge_id").is_in(ids))
            .select("tx_id", "edge_id")
            .collect()
        )
        s = s.join(m, left_on="alert_id", right_on="edge_id", how="inner")
        if tx is not None and Path(tx).exists():
            cols = [c for c in TX_COLS if c in pl.read_parquet_schema(tx)]
            t = (
                pl.scan_parquet(tx)
                .filter(pl.col("tx_id").is_in(s["tx_id"].to_list()))
                .select(cols)
                .collect()
            )
            s = s.join(t, on="tx_id", how="left")
        cal = next((c for c in CALIBRATED_COLS if c in s.columns), None)
        rea = next((c for c in REASON_COLS if c in s.columns), None)
        s = s.sort("reranker_score", descending=True, nulls_last=True)
        n = s.height
        items: list[dict[str, Any]] = []
        edge_of: dict[int, int] = {}
        for i, r in enumerate(s.iter_rows(named=True), start=1):
            tx_id = int(r["tx_id"])
            edge_of[tx_id] = int(r["alert_id"])
            ts = r.get("timestamp")
            items.append(
                {
                    "rank": i,
                    "of": n,
                    "alert_tx": tx_id,
                    "timestamp": str(ts) if ts is not None else None,
                    "from_account": _acct(r.get("from_bank"), r.get("from_account")),
                    "to_account": _acct(r.get("to_bank"), r.get("to_account")),
                    "amount": _num(r.get("amount_paid")),
                    "currency": r.get("payment_currency"),
                    "payment_format": r.get("payment_format"),
                    "detector_score": _num(r.get("detector_score")),
                    "reranker_score": _num(r.get("reranker_score")),
                    "percentile": _num(r.get("reranker_percentile")),
                    "calibrated_probability": _cap_p(_num(r.get(cal))) if cal else None,
                    "reasons": norm_reasons(r.get(rea)) if rea else [],
                }
            )
        return cls(
            items=items,
            has_calibrated=cal is not None,
            has_reasons=rea is not None,
            _edge_of=edge_of,
        )
