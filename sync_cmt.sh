#!/bin/bash
set -euo pipefail

SRC="/home/mingzhong15/github/deeplazy/"
DST="cmt.m75:/public/home/mind/zeng/github/deeplazy/"

rsync -avzh --progress "$@" \
  --exclude '.git/' \
  --exclude-from "$SRC.gitignore" \
  "$SRC" "$DST"
