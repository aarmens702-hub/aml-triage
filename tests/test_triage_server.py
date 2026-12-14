"""Triage server + precompute: scores match the re-ranker's own, chunking changes nothing, the
alerts' labels are never needed, and the MCP tool answers for the server's one alert."""

from __future__ import annotations

import json

import anyio
import polars as pl
import pytest
from mcp import Client

from aml_triage.agent import triage_server as ts
from aml_triage.reranker import RerankerConfig, run


@pytest.fixture(scope="module")
def trained(prepared, tmp_path_factory):
    """A tiny val-trained, with-score re-ranker on the fixture, plus a label-free alerts file."""
    d = tmp_path_factory.mktemp("triage")
    tx = pl.read_parquet(prepared["tx"])
    sp = pl.read_parquet(prepared["dir"] / "split.parquet")
    df = tx.join(sp, on="edge_id").with_columns(
        score=(pl.col("edge_id") % 97 / 97).cast(pl.Float32), threshold=pl.lit(0.1)
    )
    val = df.filter(pl.col("split") == "val")
    val.select("edge_id", "split", "ts", "is_laundering", "score").write_parquet(
        d / "alerts_val.parquet"
    )
    test = df.filter(pl.col("split") == "test")
    # no is_laundering / typology columns: precompute must not need them
    test.select("edge_id", "split", "ts", "timestamp", "score", "threshold").write_parquet(
        d / "alerts.parquet"
    )
    ids = sorted(test["edge_id"].to_list())[:20]
    (d / "sample.json").write_text(
        json.dumps({"alerts": [{"alert_id": i, "in_subset": False} for i in ids], "subset_ids": []})
    )
    cfg = RerankerConfig(max_rounds=20, early_stopping_rounds=5, cv_folds=2, nthread=1)
    run(
        prepared["tx"],
        prepared["dir"] / "split.parquet",
        d / "alerts_val.parquet",
        d / "alerts.parquet",
        d / "sample.json",
        d / "rr",
        cfg,
        strict_past=False,
        verbose=False,
    )
    return {"dir": d, "prepared": prepared, "test": test, "sample_ids": ids}


def _precompute(trained, out, **kw):
    d, prep = trained["dir"], trained["prepared"]
    return ts.precompute_triage(
        alerts=d / "alerts.parquet",
        model_dir=d / "rr",
        transactions=prep["tx"],
        split=prep["dir"] / "split.parquet",
        out=out,
        memory_limit="256MB",
        threads=1,
        verbose=False,
        **kw,
    )


def test_precompute_matches_the_reranker_and_chunking_is_invisible(trained, tmp_path):
    stats = _precompute(trained, tmp_path / "a.parquet", before=None, chunk=7)
    one = _precompute(trained, tmp_path / "b.parquet", before=None, chunk=10_000)
    a = pl.read_parquet(tmp_path / "a.parquet")
    b = pl.read_parquet(tmp_path / "b.parquet")
    assert a.columns == list(ts.SCORE_COLUMNS)
    assert a.height == trained["test"].height == stats["n_alerts"] == one["n_alerts"]
    assert a.equals(b)  # 7-alert chunks give exactly the single-pass result
    assert a["alert_id"].is_sorted() and a["alert_id"].n_unique() == a.height
    # same scores as the re-ranker's own scoring of its sample
    ref = pl.read_parquet(trained["dir"] / "rr" / "scores.parquet")
    j = ref.join(a, left_on="edge_id", right_on="alert_id")
    assert j.height == len(trained["sample_ids"])
    assert (j["score"] - j["reranker_score"]).abs().max() < 1e-9
    # detector score passed through; percentile in (0, 100], max = 100
    det = trained["test"].select(pl.col("edge_id").alias("alert_id"), "score")
    k = a.join(det, on="alert_id")
    assert (k["detector_score"] - k["score"].cast(pl.Float64)).abs().max() < 1e-6
    assert a["reranker_percentile"].min() > 0 and a["reranker_percentile"].max() == 100
    assert a.sort("reranker_score")["reranker_percentile"][-1] == 100
    side = json.loads((tmp_path / "a.json").read_text())
    assert side["detector_threshold"] == pytest.approx(0.1) and side["strict_past"] is False
    assert side["peak_rss_mb"] > 0 and side["seconds"] >= 0


def test_precompute_before_date_filters_alerts(trained, tmp_path):
    test = trained["test"]
    cut = test["timestamp"].sort()[test.height // 2]
    stats = _precompute(trained, tmp_path / "c.parquet", before=cut.isoformat(), chunk=50)
    a = pl.read_parquet(tmp_path / "c.parquet")
    expected = set(test.filter(pl.col("timestamp") < cut)["edge_id"].to_list())
    assert set(a["alert_id"].to_list()) == expected and stats["n_alerts"] == len(expected)


@pytest.fixture()
def scores(tmp_path):
    p = tmp_path / "triage_scores.parquet"
    pl.DataFrame(
        {
            "alert_id": [11, 22, 33],
            "detector_score": [0.02, 0.5, 0.97],
            "reranker_score": [0.01, 0.4, 0.93],
            "reranker_percentile": [33.3, 66.7, 100.0],
        }
    ).write_parquet(p)
    (tmp_path / "triage_scores.json").write_text(json.dumps({"detector_threshold": 0.0167}))
    return p


def test_triage_record(scores):
    r = ts.triage_record(scores, 33, 0.0167)
    assert r["found"] and r["alert_id"] == 33
    assert (r["detector_score"], r["reranker_score"], r["reranker_percentile"]) == (
        0.97,
        0.93,
        100.0,
    )
    assert "\n" not in r["explanation"] and "top 10%" in r["explanation"]
    assert "0.017" in r["explanation"]  # the alert threshold is named
    assert "below the median" in ts.triage_record(scores, 11)["explanation"]
    missing = ts.triage_record(scores, 44)
    assert missing["found"] is False and "detector_score" not in missing


def test_server_offers_one_read_only_tool_for_its_alert(scores):
    server = ts.build_server(scores, 22, ts._threshold(scores))

    async def go():
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
            res = await c.call_tool("triage_score", {})
            return tools, res

    tools, res = anyio.run(go)
    assert [t.name for t in tools] == ["triage_score"]
    assert tools[0].annotations.read_only_hint is True
    assert tools[0].input_schema.get("properties", {}) == {}
    sc = res.structured_content
    # the alert id is the raw edge_id (a label leak): never in the tool output (security review)
    assert not res.is_error and "alert_id" not in sc and sc["reranker_percentile"] == 66.7
    assert set(sc) == {
        "found",
        "detector_score",
        "reranker_score",
        "reranker_percentile",
        "explanation",
    }


def test_cli_args(scores):
    ns = ts.parse_args(["--alert-id", "22", "--scores", str(scores)])
    assert ns.alert_id == 22 and ns.scores == scores
    with pytest.raises(SystemExit):
        ts.parse_args([])
    assert ts._threshold(scores) == pytest.approx(0.0167)
    assert ts._threshold(scores.with_name("nope.parquet")) is None
