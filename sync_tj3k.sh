#!/bin/bash
set -euo pipefail

SRC="/home/mingzhong15/github/deeplazy/"
DST="tj.3k:/thfs4/home/xuyong/zeng/github/deeplazy/"

rsync -avzh --progress "$@" \
  --exclude '.git/' \
  --exclude-from "$SRC.gitignore" \
  "$SRC" "$DST"
