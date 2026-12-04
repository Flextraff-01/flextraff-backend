#!/bin/sh
# Same checks as CI (T7). Install as a git hook with:
#   ln -s ../../infra/scripts/pre-push-lint.sh .git/hooks/pre-push
set -eu
ruff check .
pytest -q
