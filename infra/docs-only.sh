#!/usr/bin/env bash
# Use a narrow allowlist. Renames out of runtime paths must trigger a deployment.
set -euo pipefail

[ "$#" = 2 ] && [ "$1" != "$2" ] || exit 1
git diff --no-renames --quiet "$1" "$2" -- . \
  ':(exclude,top)README.md' ':(exclude,top)CHANGELOG.md' ':(exclude,glob,top)docs/**/*.md'
