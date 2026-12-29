import os
import shutil
from pathlib import Path

import pytest

from aml_triage.data import convert_transactions
from aml_triage.patterns import label_transactions, parse_patterns
from aml_triage.split import temporal_split

FIXTURES = Path(__file__).parent / "fixtures"
TRANS_CSV = FIXTURES / "mini_Trans.csv"
PATTERNS_TXT = FIXTURES / "mini_Patterns.txt"


@pytest.fixture(scope="session", autouse=True)
def _alias_key(tmp_path_factory):
    """A throwaway account-alias key for the whole test session, so tests never create or read
    the real ``data/keys/account_alias.key`` (agent/store.py, ``ALIAS_KEY_ENV``)."""
    from aml_triage.agent.store import ALIAS_KEY_ENV

    old = os.environ.get(ALIAS_KEY_ENV)
    os.environ[ALIAS_KEY_ENV] = str(tmp_path_factory.mktemp("keys") / "account_alias.key")
    yield os.environ[ALIAS_KEY_ENV]
    if old is None:
        os.environ.pop(ALIAS_KEY_ENV, None)
    else:
        os.environ[ALIAS_KEY_ENV] = old


@pytest.fixture(scope="session")
def prepared(tmp_path_factory):
    """Fixture data converted, labelled and split (shared by tests; treat as read-only)."""
    import polars as pl

    d = tmp_path_factory.mktemp("prepared")
    tx = d / "transactions.parquet"
    stats = convert_transactions(TRANS_CSV, tx, accounts_out=d / "accounts.parquet")
    pats = parse_patterns(PATTERNS_TXT)
    report = label_transactions(tx, pats, d / "typology.parquet")
    split, info = temporal_split(pl.read_parquet(tx, columns=["edge_id", "ts", "is_laundering"]))
    split.write_parquet(d / "split.parquet")
    return {
        "dir": d,
        "tx": tx,
        "stats": stats,
        "patterns": pats,
        "report": report,
        "split": split,
        "split_info": info,
    }


@pytest.fixture()
def raw_dir(tmp_path):
    """A data/raw-style folder holding the fixture under the HI-Small file names."""
    raw = tmp_path / "raw"
    raw.mkdir()
    shutil.copy(TRANS_CSV, raw / "HI-Small_Trans.csv")
    shutil.copy(PATTERNS_TXT, raw / "HI-Small_Patterns.txt")
    return raw
