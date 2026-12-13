# Markup Diff Review for VS Code

デスクトップ版VS Codeで動作する試作拡張である。信頼済みのローカルワークスペースからGit管理下の `.md`、`.markdown`、`.adoc` を1ファイル選び、`HEAD` と保存済みの内容を比較する。

## ランタイム入りVSIXをローカルで作る

ビルドする端末にはNode.js 20以上とnpm、uv、Pythonを用意する。macOSではPython 3.12以上、Windows x64では[公式CPython 3.12.10 x64](https://www.python.org/downloads/release/python-31210/)を用意する。ビルドにはインストール先と同じOS・アーキテクチャのPythonとNode.jsを使用する。初回は依存の取得にネットワーク接続が必要である。

macOS x64・arm64ではソースのルートで実行する。

```bash
./bin/build-exe.sh --vscode-bridge
./bin/package-vscode-vsix.sh --with-runtime
```

Windows x64ではソースのルートでPowerShellを使う。

```powershell
.\bin\build-exe.ps1 --vscode-bridge
npm --prefix extensions/vscode run package-vsix -- --with-runtime
```

対象別のVSIXは `dist/markup-diff-review-darwin-x64-0.0.2.vsix` のように `dist/` に出力される。拡張、本体、CPythonと依存、AsciiDoc変換用Node.jsとAsciidoctor.jsを含む。生成したバイナリの再配布を判断する場合は、ソース内の `docs/distribution/vscode-vsix.md` の対象部品と手順を確認する。

## 通常のウィンドウにインストールして比較する

1. デスクトップ版VS Code 1.96以上と、VS Codeの環境から呼び出せるGit 2.30.0以上を用意する。
2. VS Codeの拡張機能ビューの「…」から「VSIXからインストール…」を選び、対象OS・アーキテクチャの `.vsix` ファイルを開く。ランタイム入りVSIXの同梱実行ファイルを使う場合は、ユーザー設定の `markupDiffReview.executablePath` と `markupDiffReview.pythonPath` を空にする。
3. 比較対象のGitリポジトリをフォルダーとして開き、対象フォルダーを信頼する。HEADに含まれる文書を変更・保存し、エクスプローラーまたはエディターで右クリックして「Markup Diff Review: HEADと表示結果を比較」を選ぶ。差分詳細と元画面比較で変更前後の表示を確認できる。

## 外部実行ファイルまたはPythonを使う

macOSでは `./bin/package-vscode-vsix.sh`、Windowsでは `npm --prefix extensions/vscode run package-vsix` で通常の `dist/markup-diff-review-0.0.2.vsix` を作り、同じ手順でインストールする。VS Codeで「Preferences: Open User Settings (JSON)」を開き、次のいずれかを設定する。

- `markupDiffReview.executablePath` に、上の `--vscode-bridge` で作成した `dist/markup-diff-review-vscode-…` の絶対パスを指定する。Windowsでは `markup-diff-review-vscode-windows-x64.exe` を指定する。
- Pythonの経路を使う場合は、VSIXと同じソース版のルートで `uv sync --locked --no-dev` を実行する。`markupDiffReview.pythonPath` に、macOSなら `.venv/bin/python`、Windowsなら `.venv/Scripts/python.exe` の絶対パスを指定する。AsciiDocを比較する場合はNode.jsとnpmも用意し、macOSでは `./bin/prepare-asciidoctor-runtime.sh`、Windowsでは `.\bin\prepare-asciidoctor-runtime.ps1` を実行する。

両方の設定がある場合は `markupDiffReview.executablePath` が優先される。ユーザー設定が空で同梱ランタイムがある場合は同梱ランタイムを使う。

[VS Codeの拡張パッケージの作成とインストール](https://code.visualstudio.com/api/working-with-extensions/publishing-extension#packaging-extensions)

既定のコメントDBは、対象文書を開いたワークスペースフォルダー直下の `review.sqlite3` である。Web UIで同じDBを指定すると、同じ比較で保存済みコメントを確認できる。開いたレビュー画面は比較開始時点の内容を使う。保存後の内容を確認するには比較コマンドを再実行する。

## 開発ホストで試す

1. Python 3.12以上、uv、Git 2.30.0以上、デスクトップ版VS Codeを用意する。Markup Diff Reviewのソースのルートで `uv sync --locked --no-dev` を実行する。AsciiDocを比較する場合はNode.jsとnpmを用意し、macOSでは `./bin/prepare-asciidoctor-runtime.sh`、Windows PowerShellでは `.\bin\prepare-asciidoctor-runtime.ps1` を実行する。
2. 比較対象のフォルダーを通常のVS Codeウィンドウで開いている場合は、先にそのフォルダーを閉じる。開いたまま使う場合は、下の「開発ホストで対象フォルダーが開かない場合」を参照する。ソースのルートで `code --extensionDevelopmentPath="$PWD/extensions/vscode" /path/to/document-repository` を実行する。最後の引数には比較する文書があるGitリポジトリのパスを指定する。
3. タイトルに「拡張機能開発ホスト」または「Extension Development Host」と表示されたウィンドウで、対象フォルダーがエクスプローラーに表示されていることを確認する。対象文書を保存し、エクスプローラーまたはエディターの右クリックで「Markup Diff Review: HEADと表示結果を比較」を選ぶ。
4. 差分詳細と元画面比較を切り替える。選択中の差分に対して「コメントを書く」または「コメントの状態を変更」を選ぶ。

開発ホストでは、利用者設定が空の場合にソース直下の `.venv` を使用する。

## 開発ホストで対象フォルダーが開かない場合

開発ホストに「ようこそ」が表示され、エクスプローラーに対象フォルダーが表示されない場合は、そのフォルダーが通常のVS Codeウィンドウで開いていないか確認する。VS Codeは、すでに開いているフォルダーを開発ホストの起動対象から除外する。

通常のウィンドウで対象フォルダーを閉じ、空の開発ホストのウィンドウも閉じてから、起動コマンドを実行し直す。同じ拡張の開発ホストを開いたまま再実行すると、そのウィンドウが再読み込みされる。

macOSで通常のウィンドウの対象フォルダーを開いたままにするには、ソースのルートで次のように一時プロファイルを使って別インスタンスを起動する。`/path/to/document-repository` は対象のGitリポジトリの絶対パスに置き換える。

```bash
profile=$(mktemp -d "${TMPDIR:-/tmp}/markup-diff-review-vscode.XXXXXX") &&
  env -u VSCODE_IPC_HOOK_CLI code \
    --user-data-dir="$profile" \
    --extensions-dir="$profile/extensions" \
    --extensionDevelopmentPath="$PWD/extensions/vscode" \
    "/path/to/document-repository"
```

別インスタンスでフォルダーの信頼を確認された場合は、対象フォルダーを信頼してから比較コマンドを実行する。[VS Codeの別インスタンスの起動方法](https://code.visualstudio.com/docs/configure/command-line#_isolating-vs-code-instances)
