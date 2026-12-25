# 受領者向け条件

v1.0.0は対象タグのソースを配布する。本体の独自部分にはMIT Licenseを適用する。

## 第三者ソフトウェア

ソースには、本体の許諾本文と第三者ソフトウェアの通知を含める。Python、lxmlその他の依存は利用者の環境で各配布元から取得し、それぞれのライセンスに従って利用する。

## ローカルビルドしたWindows EXEを再配布する場合

ビルド環境によっては、Windows用EXEにCPythonとMicrosoft Visual C++ランタイムが含まれる。EXEを配布する人は、実際に同梱する部品とその版の条件を確認する。

CPython 3.14.11を同梱する場合は、[CPythonのWindows向け追加条件](https://github.com/python/cpython/blob/v3.14.11/PC/crtlicense.txt)と、適用される[Microsoft Visual C++ランタイムの利用条件](https://visualstudio.microsoft.com/license-terms/vs2022-cruntime/)を確認し、これらに同意の上で使用する。CPythonのライセンス本文は、対応資料の `notices/runtime/cpython/LICENSE.txt` と、アプリの「OSSライセンス」画面からも確認できる。

このMicrosoftコードを含むプログラムを再配布する場合は、Microsoftの再配布条件に従い、外部の利用者と再配布者に、Microsoftの条件と同等以上に当該コードを保護する条件への同意を求める。これらの条件の適用範囲は、同梱するMicrosoftコードである。

## アプリ独自部分の条件（MIT）

アプリ独自部分にはMIT Licenseを適用する。著作権表示は `Copyright (c) 2026 jirokichi` であり、許諾本文は [LICENSE](../../LICENSE) を参照する。同じ本文を対応資料に含め、Python配布物にも同梱する。

本体の利用・複製・改変・再配布・販売等はMIT Licenseの条件に従う。複製または実質的な部分へ著作権表示と許諾表示を保持する。原文は <https://opensource.org/license/mit> を参照し、対応資料のLICENSEを適用本文の正本とする。

## LGPLへの対応に関する許諾

受領者が、同梱LGPLライブラリを改変した版または互換性のある版と組み合わせ、自己の使用のために本アプリを動かす目的に限り、アプリ独自部分の必要な改変・再ビルド・再リンクを許諾する。その改変をデバッグするために必要な解析も許諾する。

本体の一般への再配布は上記のMIT Licenseに従う。上記のLGPL対応に必要な許諾と、第三者ライセンスが認める権利を本体条件によって制限しない。第三者ソフトウェアの権利とアプリ独自部分の権利を区別し、同梱ソフトウェア全体をMIT Licenseへ変更したとは扱わない。

## ソースの提供と保管

公開用リポジトリは [markup-diff-review-pub](https://github.com/jirokichi-dev/markup-diff-review-pub) である。GitHub Releaseから対象タグのSource codeを取得できる。対象版の固定commitを記録する。

更新・問い合わせ・配布判断は `jirokichi` が担当する。配布済み各版のソース・タグ・配布記録を保持する。公開時の問い合わせ先は公開先リポジトリのGitHub Issuesである。
