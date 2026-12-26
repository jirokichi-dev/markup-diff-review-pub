# VS Code拡張の構成と配布条件

## 利用形態

| 形態 | 構成と対象 | 利用者の準備 |
| --- | --- | --- |
| 通常のVSIX | 拡張のJavaScript・Webview資産・Pythonブリッジ・MIT許諾本文。デスクトップ版VS Code向け | システムGit。同じソース版のPython環境と変換ランタイム、または対応する比較専用実行ファイルを用意し、絶対パスをユーザー設定に指定する |
| ランタイム入りVSIX | 通常のVSIXに比較専用の単一実行ファイルを追加。macOS x64・arm64、Windows x64を対象とする | デスクトップ版VS Code、システムGit。ビルドする人が対象OS・アーキテクチャで同梱版を生成する |
| 外部実行ファイル指定 | 通常のVSIXと別に、対応する比較専用実行ファイルを配置する。生成できる対象は同梱版と同じ | デスクトップ版VS Code、システムGit、比較専用実行ファイル。ユーザー設定に実行ファイルの絶対パスを指定する |

対応形式は保存済みのMarkdown（.md、.markdown）とAsciiDoc（.adoc）である。対象は信頼済みのローカルGitワークスペースである。コマンドと導入手順は [VS Code拡張のREADME](../../extensions/vscode/README.md) を参照する。

プロジェクトが配布するVSIXを検討する場合、通常版の候補はMITの拡張・ブリッジとその許諾本文である。固定版のvsceは生成ツールとして利用する。同梱版と別渡しの実行ファイルについては、作成した人が、以下の部品の構成証跡と適用条件を確認してから配布方法を判断する。

## 比較実行ファイルの構成

| 部品 | 版と取得元 | 条件と照合 |
| --- | --- | --- |
| Markup Diff Review・Pythonブリッジ | 同じソース版の1.0.1。拡張マニフェストは0.0.2 | 本体と拡張のMIT許諾本文を保持する。ビルドでは製品のテンプレート・静的資産・管理中の第三者通知も収集する |
| CPython | Windows x64は公式3.14.11。macOSは実際にビルドしたPythonの版と取得元を記録する | ビルド元CPythonに付属するLICENSE.txtを収録し、内包ライブラリの通知を現物と照合する。Windowsでは公式配布物のVisual C++ランタイムを含む場合があり、適用契約・同梱ファイルの由来・受領条件は[受領者向け条件](recipient-terms.md)に従って確認する |
| Python依存 | uv.lockの対象プラットフォーム用配布物。lxml 6.1.1、pydantic-core 2.50.5、MarkupSafe 3.0.3など | ライセンス本文と著作権・付属通知を保持する。Windowsの固定wheelは[監査台帳](windows-x64.json)で確認する。lxml内包ライブラリおよびpydantic-coreのRust内包部品は拡張子で判定せず、対象wheelの由来とビルド入力に照合する |
| PyInstaller | uv.lockの6.21.0と固定フック | 実行ファイルに入るbootloaderに[PyInstallerの例外条項](https://pyinstaller.org/en/v6.21.0/license.html)を確認する。ビルドツールの版と利用したbootloaderを記録する |
| Node.js | 公式配布物24.24.0。OS・アーキテクチャ別のSHA-256を準備スクリプトで照合する | MITおよび内包部品の通知を含む配布物の LICENSE を保持する。対象バイナリと同じ版を照合する。[Node.js公式配布元](https://nodejs.org/download/release/v24.24.0/) |
| Asciidoctor.js | npm lockfileの asciidoctor と @asciidoctor/core は4.0.6 | MITの許諾とバンドルに含まれる通知を実物と照合する。固定npm依存とそれぞれのライセンス原文を保持する。[Asciidoctor.js公式ソース](https://github.com/asciidoctor/asciidoctor.js) |
| Git | 2.30.0以上を利用者の環境から呼び出す | Git本体や補助プログラムは収録対象外である。配布する場合はGPLv2と対象パッケージの付属部品の条件を確認する。[Gitのライセンス](https://git-scm.com/about) |

公式lxml wheelのうちWindows x64向けの資料では、libxml2・libxslt等と静的リンクされるlibiconvのLGPL 2.1以降の条件を確認している。対応ソース、パッチ、再リンクに必要なアプリケーション側資料、改変版を実行できる手順とその提供方法を対象成果物に対応付ける。現行の[Windows再ビルド手順](rebuild-windows.md)には改変と再リンクの検証がある。macOSで作成する場合も、対象wheelと実アーカイブから内包部品を特定し、適用される条件を確認する。[lxmlの付属ライブラリ一覧](https://github.com/lxml/lxml/blob/master/LICENSES.txt)、[GNU LGPL 2.1](https://www.gnu.org/licenses/old-licenses/lgpl-2.1.en.html)

macOS x64のローカル検証では、pyenvのCPython 3.12.2からHomebrewのGNU gettext 1.0のlibintlと、OpenSSL 3.6.4のlibssl・libcryptoが収録対象になった。libintlはCPython本体のリンク先であり、再配布時はLGPLに基づく対応ソース・改変版への差し替えと実行の条件を確認する。OpenSSL 3のApache 2.0許諾と付属通知も実物に対応付ける。対話的な行編集機能を使用しないため、VS Code用ビルドではGNU ReadlineのPython拡張を収集対象から外す。この構成証跡は、他のmacOS環境やPython配布物についても取得する。[GNU gettextのライセンス](https://www.gnu.org/software/gettext/manual/html_node/Licenses.html)、[OpenSSLのライセンス](https://www.openssl-library.org/source/license/)

配布判断時は、固定ソース、拡張VSIX、内部の実行ファイルの版とSHA-256、収録ファイルの一覧と出所、通知一式を照合する。Windowsでは実行ファイルを bin/audit_windows_bundle.py に指定して通知とネイティブ構成の証跡を作成できる。再リンクの受領者手順とMicrosoftコードの再配布条件は、その証跡と別に適用契約・実物に照らして確認する。[Microsoft Visual C++再配布条件](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files)

## 互換実行ファイルの契約

互換実行ファイルは --protocol-version でバージョン1を標準出力へ出力して正常終了する。通常の起動では --document、--db、--output、--author、--asset-base、--csp-source、--script、--css の引数を受け付ける。拡張は対象ワークスペースを作業ディレクトリとして実行ファイルを直接起動する。既存のWebサービス用EXEの入口はTyper CLIとサーバーであり、比較タブの標準入出力には比較専用入口を使う。

標準入力と標準出力にUTF-8で1行1JSONのメッセージを送る。要求には数値の id と action を含める。render は差分詳細、統合表示、元画面比較のHTMLを出力先に作り、相対パスを detail、unified、original の各キーで返す。comments、add、status は同じ比較結果とコメントDBを使用する。各応答は同じ id を含め、成功時は result、失敗時は文字列の error を返す。標準出力は応答に使用し、診断は標準エラーに出力する。標準入力がEOFになると、比較セッションの一時資産を解放して終了する。実装の参照先は [bridge.py](../../extensions/vscode/bridge.py) である。
