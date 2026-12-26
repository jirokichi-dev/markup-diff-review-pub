# ソース配布とWindowsローカルビルドの案内

v1.0.0は対象タグのソースを配布する。GitHub ReleaseのSource codeを展開し、[READMEの起動手順](../../README.adoc)で実行する。

配布先は [markup-diff-review-pub](https://github.com/jirokichi-dev/markup-diff-review-pub) である。配布する版のタグと固定commitはReleaseで確認できる。

本体はMIT Licenseを適用し、著作権表示は `Copyright (c) 2026 jirokichi` とする。Pythonと実行時の依存は利用者の端末で各配布元から取得する。第三者ソフトウェアには各部品の条件を適用する。

更新・問い合わせ・配布判断の担当は `jirokichi` である。公開時の問い合わせ先は公開先リポジトリのGitHub Issuesとし、ローカル準備中は公開窓口未設置である。正式配布した各版のソースと配布記録を保持する。

## Windows用EXEをローカルで作成する場合

自分の端末で必要になった場合は、[Windows再ビルド手順](rebuild-windows.md)を参照する。CPythonとMicrosoft製ランタイムを同梱したEXEの再配布には、[利用条件](recipient-terms.md)の「ローカルビルドしたWindows EXEを再配布する場合」が適用される。以下は、EXEの構成確認と再リンクのために別途生成する資料に関する案内である。

## 内容と照合

- `distribution.json`: アプリ版、source commit、配布入力の未コミット変更の有無、添付物のhash。
- `LICENSE`: 本体のMIT許諾本文。アプリソース内の同名ファイルと同じ正本を格納する。
- `artifacts/`: 記録の作成時に指定したEXE、構成証跡、再リンク報告やpatch。
- `application/markup-diff-review-source.tar`: 再ビルドに使う対象commitのアプリソース、ビルド定義とlockfile。
- `sources/`: lxmlと内包ライブラリの固定ソース、静的ライブラリ、原版wheel。
- `notices/`: ライセンス本文、著作権表示、付随通知。
- `docs/distribution/`: 再ビルド手順と受領者向け条件。
- `manifest.json`: 全ファイルのSHA-256。`ledger.json`に対象と確認状態を記録する。

作成した対応資料を保存し、EXEのSHA-256を `distribution.json` の記録と照合する。アプリソースのtarを別のディレクトリへ展開し、その中の `markup-diff-review/` に移動する。READMEのPython環境を用意し、`uv run python bin/distribution_materials.py --verify-record <recordの場所>`で資料を照合する。改変・欠落・余分なファイルがある場合は失敗する。アプリソースのGit checkoutは必須ではない。

## 再リンク

`rebuild-windows.md`のGit、Visual Studio C++ x64、対象Windows SDK、Python 3.14.11 x64等を用意する。Gitはソースへのpatch適用に使用する。標準ビルドツールと固定Python/Node/npm依存の初回準備には公式配布元への接続が必要になる場合がある。

アプリソースのルートで、次のPowerShell例により同梱取得物をcacheへ置く。`$record`は展開した資料の場所へ設定する。

```powershell
$record = 'C:\materials\対象のrecord-ID'
$cache = Join-Path (Get-Location) 'build/distribution-cache'
$ledger = Get-Content (Join-Path $record 'ledger.json') -Raw | ConvertFrom-Json
foreach ($asset in $ledger.assets) {
    $directory = Join-Path $cache $asset.sha256
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    Copy-Item (Join-Path (Join-Path $record 'sources') $asset.filename) (Join-Path $directory $asset.filename)
}
uv run python bin/distribution_materials.py --verify-assets
```

続いて`rebuild-windows.md`の手順を使う。スクリプトはlibiconvに文字コード別名を追加し、原版で失敗する変換が改変版で成功すること、lxmlの再リンク、改変pydを含む検証用exeの起動を確認する。正式exeを上書きしない。実測compiler・SDKと入力hashは対応資料の再リンク報告を参照する。

ライブラリ等の条件は`notices/`を参照する。アプリ独自部分のMIT許諾と改変・再リンク・デバッグについては`LICENSE`と`recipient-terms.md`を参照する。本案内やhash検証の成功だけで配布承認済みとはならない。
