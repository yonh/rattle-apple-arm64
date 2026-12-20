#!/usr/bin/env bash
# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

# cached.sh --unproved [--target TARGET] CRATES OUTPUT
# Runs stage0.sh with content-addressed reuse in STAGE0_CACHE_DIR.
# WORK has to be set, just as a caller that wants reuse already has to keep it.

set -euo pipefail

if [[ ${1:-} != --unproved ]]; then
  echo "usage: $0 --unproved [--target linux|macos|ios|ios-simulator] CRATES OUTPUT" >&2
  exit 2
fi
if [[ -z ${WORK:-} ]]; then
  echo "error: cached.sh needs an explicit WORK directory" >&2
  exit 2
fi

target=linux
if [[ ${2:-} = --target ]]; then
  target=${3:-}
  crates=${4:-}
else
  crates=${2:-}
fi
if [[ -z $crates ]]; then
  echo "usage: $0 --unproved [--target linux|macos|ios|ios-simulator] CRATES OUTPUT" >&2
  exit 2
fi
case "$target" in
  linux|macos|ios|ios-simulator) ;;
  *) echo "unsupported stage 0 target: $target" >&2; exit 2 ;;
esac

here=$(dirname "$(realpath "$0")")
cache=${STAGE0_CACHE_DIR:-$HOME/.cache/rattle-stage0}

python3 "$here/cache.py" restore "$crates" "$WORK" "$target" "$cache"
set +e
"$here/stage0.sh" "$@"
rc=$?
set -e
python3 "$here/cache.py" save "$crates" "$WORK" "$target" "$cache"
exit "$rc"
