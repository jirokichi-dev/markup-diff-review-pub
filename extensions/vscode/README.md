# Markup Diff Review for VS Code

デスクトップ版VS Codeの Extension Development Hostで使用する開発用の試作である。信頼済みのローカルワークスペースからGit管理下の `.md`、`.markdown`、`.adoc` を1ファイル選び、`HEAD` と保存済みの内容を比較する。

1. Python 3.12以上、uv、Git 2.30.0以上、デスクトップ版VS Codeを用意する。Markup Diff Reviewのソースのルートで `uv sync --locked --no-dev` を実行する。AsciiDocを比較する場合はNode.jsとnpmを用意し、macOSでは `./bin/prepare-asciidoctor-runtime.sh`、Windows PowerShellでは `.\bin\prepare-asciidoctor-runtime.ps1` を実行する。
2. ソースのルートで `code --extensionDevelopmentPath="$PWD/extensions/vscode" /path/to/document-repository` を実行する。最後の引数には比較する文書があるGitリポジトリのパスを指定する。
3. 対象文書を保存し、エクスプローラーまたはエディターの右クリックで「Markup Diff Review: HEADと表示結果を比較」を選ぶ。
4. 差分詳細と元画面比較を切り替える。選択中の差分に対して「コメントを書く」または「コメントの状態を変更」を選ぶ。

Pythonはこのリポジトリの `.venv` を既定とする。別の環境を使う場合は、ユーザー設定の `markupDiffReview.pythonPath` へ、Markup Diff ReviewをインストールしたPython実行ファイルの絶対パスを指定する。

既定のコメントDBは、対象文書を開いたワークスペースフォルダー直下の `review.sqlite3` である。Web UIで同じDBを指定すると、同じ比較で保存済みコメントを確認できる。開いたレビュー画面は比較開始時点の内容を使う。保存後の内容を確認するには比較コマンドを再実行する。
