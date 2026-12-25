# Windows向けlxml再リンクの検証手順

この手順では、公式wheelに対応付けた固定資料からlibiconvを改変し、検証用のlxmlとアプリを再構築する。lxml 6.2.1のWindows x64用wheelと静的ライブラリは、上流の取得ログ・wheelのSHA-256・固定ソースに対応付けている。[取得元と構成の記録](../audits/lxml-6.2.1-source-trace.json)

1. Windows x64、公式の通常版CPython 3.14.11、Visual StudioのC++ Native Tools、Windows SDKとGitを準備する。実際の`cl.exe`からMSVC版を特定し、MSBuildとsetuptoolsを同じcompilerへ揃える。上流projectはv143だが、MSVC 14.5xではv145を明示する。setuptoolsには`DISTUTILS_USE_SDK=1`を設定し、異なるcompilerのLTCG objectを混在させない。SDKの版はコマンドで明示し、検証報告へ記録する。上流パッチのSDK指定は10.0.19041.0であり、別SDKでの成功を元wheelと同じビルド環境とは扱わない。
2. リポジトリを配布対象commitで取得する。PowerShellでは `$env:UV_PYTHON` に導入した3.14.11 x64の `python.exe` のフルパスを設定する。`uv sync --locked --dev`と`bin/prepare-asciidoctor-runtime.ps1`で既存のビルド依存と固定ランタイムを準備する。
3. `uv run python bin/distribution_materials.py --check`で台帳と正本を照合する。
4. `uv run python bin/distribution_materials.py --fetch`で固定URLの全取得物を保管する。初回に通信が必要である。`--verify-assets`は保管済みの全取得物をオフラインで再検証する。台帳にある5つのGitソースarchiveは親リポジトリと4つのsubmoduleを個別に含む。lxml sdist、原版wheelとWindows静的ライブラリZIPも含む。
5. x64 Native Tools環境でSDKを選び、PowerShellでは`$sdk = $env:WindowsSDKVersion.TrimEnd('\')`、`uv run python bin/relink_windows.py --sdk $sdk`を実行する。`msbuild`と`cl`がPATH上に必要である。MSBuildとsetuptoolsでSDKが異なる入力は拒否する。既存Windows Testsも同じ処理を呼ぶ。
6. スクリプトは空の作業先へソースを展開し、上流の`libiconv.patch`を適用する。さらに検証用にiconvへ`ADR-RELINK`というUTF-8の別名を追加する。原版wheelでは拒否され、再構築版では読み取れるXMLを使い、改変したライブラリが実際にリンク・実行されることを確認する。この変更と、lxmlの固定ライブラリ参照への変更は作業先のpatchへ保存する。
7. lxmlの`static-deps`の取得先を固定ディレクトリへ差し替える。公開ZIPのlibxml2 2.11.9、libxslt 1.1.45（libexslt 0.8.25）、zlib 1.4と、lxmlのビルドに使う同一MSVCで改変・コンパイルしたlibiconv 1.19を使う。固定ZIPの接尾辞`msvc-194435230`は上流の`_MSC_FULL_VER`である。元のiconvの`/GL`オブジェクトはローカルでビルドしたものへ差し替える。sdist内の生成済みCと`uv.lock`のsetuptoolsを使用する。
8. 再構築wheelを検証用ディレクトリに展開し、変更が有効であることを確認する。再構築lxmlを先に解決する環境で既存アプリをPyInstaller化し、同梱pydのhashをwheelと照合してから起動する。ローカルHTTPのライセンス画面が応答することを確認してプロセスを終了する。正式exeは上書きしない。
9. `build/relink-windows/report.json`に入力、SDK・compiler、patchと再構築wheel・exeのhash、実行結果を記録する。失敗時に成功報告を残さない。`uv run python bin/distribution_materials.py --materials v0.5.0-COMMIT`で版別資料を作り、検証結果とexe/MSIXのhashを合わせて配布責任者へ渡す。

生成した資料は候補であり、そのまま配布承認とはしない。会社が選ぶLGPLの提供方法に従い、受領者が対応ソース・パッチ・必要なリンク資料と手順を入手し、改変版を実行できることを確認する。全アプリのソース公開が自動的に必要であるとの判断はしない。

`dist/distribution/records/<ID>`は全ファイルを含む独立した資料である。`manifest.json`で各ファイルを検証できる。`objects`は同一内容を再利用する保管領域であり、新しいIDを登録しても過去IDを変更しない。同じIDに異なる内容を登録すると失敗する。`--verify-record PATH`で移動後や過去版の取得後に照合する。通常CIの一時ファイルは正式な保管先ではない。保管先・期間・アクセス権・担当者は会社の決定後に記録する。
