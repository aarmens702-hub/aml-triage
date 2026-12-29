#!/usr/bin/env bash
# Download ONLY the HI-Small files of the IBM AML Kaggle dataset (~0.48 GB total).
# Never downloads the whole dataset (~41.6 GB) or the Medium/Large files.
#
# Usage: scripts/download.sh [--accounts] [dest_dir]        (default: data/raw)
#   --accounts  also fetch HI-Small_accounts.csv (~34 MB, account -> entity registry; read only by
#               the analytics server's entity_owner tool, see docs/analytics-tools.md)
# Auth: ~/.kaggle/kaggle.json, ~/.kaggle/access_token or KAGGLE_API_TOKEN (see README).
set -euo pipefail

DATASET="ealtman2019/ibm-transactions-for-anti-money-laundering-aml"
FILES=("HI-Small_Trans.csv" "HI-Small_Patterns.txt")
ACCOUNTS=0
ARGS=()
for a in "$@"; do
  case "$a" in
    --accounts) ACCOUNTS=1 ;;
    *) ARGS+=("$a") ;;
  esac
done
DEST="${ARGS[0]:-data/raw}"
if [[ "$ACCOUNTS" == 1 ]]; then FILES+=("HI-Small_accounts.csv"); fi

cd "$(dirname "$0")/.."
KAGGLE="${KAGGLE:-.venv/bin/kaggle}"
mkdir -p "$DEST"

for f in "${FILES[@]}"; do
  if [[ -s "$DEST/$f" ]]; then
    echo "already have $DEST/$f, skipping"
    continue
  fi
  echo "downloading $f ..."
  # -f downloads a single file; Kaggle may wrap large files in a zip, --unzip extracts it.
  nice -n 10 "$KAGGLE" datasets download "$DATASET" -f "$f" -p "$DEST" --unzip
  # Older CLI versions leave "<file>.zip" behind instead of extracting.
  if [[ -f "$DEST/$f.zip" ]]; then
    unzip -o -q "$DEST/$f.zip" -d "$DEST" && rm "$DEST/$f.zip"
  fi
done

# Expected sizes from the Kaggle file listing (dataset version 8, 2025-07-08).
check() {
  local f="$1" want="$2" got
  got=$(stat -f%z "$DEST/$f" 2>/dev/null || stat -c%s "$DEST/$f")
  if [[ "$got" == "$want" ]]; then echo "ok   $f ($got bytes)"; else
    echo "WARN $f is $got bytes, Kaggle listing says $want (new dataset version or CRLF copy?)"; fi
}
check HI-Small_Trans.csv 475664283
check HI-Small_Patterns.txt 323844
if [[ "$ACCOUNTS" == 1 ]]; then check HI-Small_accounts.csv 34053187; fi
