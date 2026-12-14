import itertools

import numpy as np

from aml_triage.split import choose_cut_days


def multignn_reference(daily_totals, split_per=(0.6, 0.2, 0.2)):
    """Line-for-line port of IBM/Multi-GNN data_loading.py split search."""
    d_ts = np.array(daily_totals)
    split_scores = {}
    for i, j in itertools.combinations(range(len(d_ts)), 2):
        if j >= i:
            split_totals = [d_ts[:i].sum(), d_ts[i:j].sum(), d_ts[j:].sum()]
            s = np.sum(split_totals)
            props = [v / s for v in split_totals]
            err = [abs(v - t) / t for v, t in zip(props, split_per, strict=True)]
            split_scores[(i, j)] = max(err)
    return min(split_scores, key=split_scores.get)


def test_uniform_days():
    assert choose_cut_days(np.full(10, 100)) == (6, 8)


def test_matches_multignn_reference_on_random_days():
    rng = np.random.default_rng(0)
    for _ in range(200):
        n = int(rng.integers(3, 25))
        daily = rng.integers(0, 1000, size=n)
        daily[0] += 1
        assert choose_cut_days(daily) == multignn_reference(daily)


def test_hi_small_like_tail():
    # 10 busy days then a sparse tail (the post-period laundering days in HI-Small)
    daily = [500_000] * 10 + [50, 20, 10, 5, 3, 2, 1, 1]
    assert choose_cut_days(daily) == multignn_reference(daily)


def test_fixture_split(prepared):
    info, split = prepared["split_info"], prepared["split"]
    assert split.height == prepared["stats"]["transactions"]
    tr, va, te = (set(info[k]["days"]) for k in ("train", "val", "test"))
    assert max(tr) < min(va) and max(va) < min(te)
    for name, target in (("train", 0.6), ("val", 0.2), ("test", 0.2)):
        assert abs(info[name]["share"] - target) < 0.05
        assert info[name]["laundering"] > 0
