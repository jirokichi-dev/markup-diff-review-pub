#!/usr/bin/env bash
# 拡張のnpmスクリプトでローカル導入用VSIXを生成する。
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
npm --prefix "$root/extensions/vscode" run --silent package-vsix -- "$@"
