#!/usr/bin/env bash
# PyInstallerでMarkup Diff Reviewの実行ファイルを作成する。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

./bin/prepare-asciidoctor-runtime.sh
uv run --isolated --locked --no-default-groups --group build python -m markup_diff_review.build_exe "$@"
