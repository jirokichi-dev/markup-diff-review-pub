#!/usr/bin/env bash
# AsciiDoc差分制約サンプルをAntoraでビルドしてMarkup Diff Reviewを起動する。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SAMPLE_DIR="$REPOSITORY_ROOT/sample/asciidoc-edge-cases"

if ! command -v uv >/dev/null 2>&1; then
  echo "uvが見つからない。READMEの前提条件に従ってuvをインストールする必要がある。" >&2
  exit 1
fi

if ! command -v npm >/dev/null 2>&1; then
  echo "npmが見つからない。Node.js 20以上とnpmをインストールする必要がある。" >&2
  exit 1
fi

# 初回だけ固定済みのAntora依存関係を導入し、2つの比較サイトを毎回再生成する。
if [[ ! -x "$SAMPLE_DIR/node_modules/.bin/antora" ]]; then
  (cd "$SAMPLE_DIR" && npm ci)
fi
"$SAMPLE_DIR/build.sh"

cd "$REPOSITORY_ROOT"
exec uv run markup-diff-review \
  sample/asciidoc-edge-cases/build/old-site \
  sample/asciidoc-edge-cases/build/new-site \
  "$@"
