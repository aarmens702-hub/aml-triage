#!/usr/bin/env bash
# Full pipeline on HI-Small, one heavy step at a time, niced.
set -euo pipefail
cd "$(dirname "$0")/.."
nice -n 10 .venv/bin/python scripts/prepare_data.py
nice -n 10 .venv/bin/python scripts/build_features.py
nice -n 10 .venv/bin/python scripts/train_baseline.py
