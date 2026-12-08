/** 共有のPython処理を起動し、ローカル比較結果をVS Codeのタブへ表示する。 */
"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const readline = require("node:readline");
const vscode = require("vscode");

const views = new Set(["detail", "unified", "original"]);

/** 起動元contextへ比較コマンドを登録する。 */
function activate(context) {
  const registration = vscode.commands.registerCommand(
    "markupDiffReview.compareDocument",
    async (uri) => {
      try {
        await compareDocument(context, uri ?? vscode.window.activeTextEditor?.document.uri);
      } catch (error) {
        vscode.window.showErrorMessage("Markup Diff Review: " + error.message);
      }
    },
  );
  context.subscriptions.push(registration);
}

/** context内でsourceの保存を確認し、比較タブと専用のPythonプロセスを開始する。 */
async function compareDocument(context, source) {
  const folder = source && vscode.workspace.getWorkspaceFolder(source);
  if (
    !vscode.workspace.isTrusted || source?.scheme !== "file" ||
    folder?.uri.scheme !== "file" || !/\.(?:md|markdown|adoc)$/i.test(source.fsPath)
  ) {
    throw new Error("信頼済みのローカルワークスペースでMarkdownまたはAsciiDocを選択する。");
  }
  const document = vscode.workspace.textDocuments.find(
    (candidate) => candidate.uri.toString() === source.toString(),
  );
  if (document?.isDirty) {
    const selection = await vscode.window.showWarningMessage(
      "保存してからHEADと比較する。", "保存して比較",
    );
    if (selection !== "保存して比較" || !(await document.save())) return;
  }

  const configured = vscode.workspace.getConfiguration("markupDiffReview").get("pythonPath");
  if (configured && !path.isAbsolute(configured)) {
    throw new Error("Python実行ファイルには絶対パスを指定する。");
  }
  const venvExecutable = process.platform === "win32" ? "Scripts/python.exe" : "bin/python";
  const python = configured || path.resolve(context.extensionPath, "../../.venv", venvExecutable);
  const output = await fs.mkdtemp(path.join(os.tmpdir(), "markup-diff-review-vscode-"));
  const assets = vscode.Uri.file(path.join(output, "assets"));
  const media = vscode.Uri.joinPath(context.extensionUri, "media");
  const panel = vscode.window.createWebviewPanel(
    "markupDiffReview",
    "Markup Diff Review — " + path.basename(source.fsPath),
    vscode.ViewColumn.Beside,
    { enableScripts: true, localResourceRoots: [assets, media] },
  );
  const webview = panel.webview;
  const mediaUrl = (name) => webview.asWebviewUri(vscode.Uri.joinPath(media, name)).toString();
  const bridge = new ReviewProcess(python, [
    "-X", "utf8", path.join(context.extensionPath, "bridge.py"),
    "--document", source.fsPath,
    "--db", path.join(folder.uri.fsPath, "review.sqlite3"),
    "--output", output,
    "--author", "Reviewer",
    "--asset-base", webview.asWebviewUri(assets).toString() + "/",
    "--csp-source", webview.cspSource,
    "--script", mediaUrl("review.js"),
    "--css", mediaUrl("review.css"),
  ], folder.uri.fsPath);
  let closed = false;
  const dispose = panel.onDidDispose(() => {
    closed = true;
    bridge.close();
  });
  context.subscriptions.push(panel, dispose);
  bridge.finished.then(() => fs.rm(output, { recursive: true, force: true })).catch(() => {});

  let pages;
  let view = "detail";
  let busy = false;
  /** 現在の画面へcanonicalなdiffIdを初期選択として渡す。 */
  async function show(diffId = "") {
    const content = await fs.readFile(path.join(output, pages[view]), "utf-8");
    if (!closed) {
      webview.html = content.replace(
        'data-vscode-diff-selection=""',
        'data-vscode-diff-selection="' + encodeURIComponent(diffId) + '"',
      );
    }
  }
  try {
    pages = await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Window, title: "Markup Diff Reviewで文書を比較中" },
      () => bridge.request({ action: "render" }),
    );
    if (closed) return;
    await show();
  } catch (error) {
    if (closed) return;
    panel.dispose();
    throw error;
  }

  const messages = webview.onDidReceiveMessage(async (message) => {
    if (busy || closed || !message || typeof message.diffId !== "string") return;
    busy = true;
    try {
      if (message.action === "view" && views.has(message.view)) {
        view = message.view;
        await show(message.diffId);
      } else if (message.diffId && await changeComment(bridge, message)) {
        try {
          pages = await bridge.request({ action: "render" });
          await show(message.diffId);
        } catch (error) {
          throw new Error("コメントは保存されたが、画面を更新できない。 " + error.message);
        }
      }
    } catch (error) {
      if (!closed) vscode.window.showErrorMessage("Markup Diff Review: " + error.message);
    } finally {
      busy = false;
    }
  });
  panel.onDidDispose(() => messages.dispose());
}

/** messageで指定された差分のコメント操作を受け付け、bridgeへ保存する。 */
async function changeComment(bridge, message) {
  const diffId = message.diffId;
  if (message.action === "add") {
    const body = await vscode.window.showInputBox({
      title: "レビューコメントを書く",
      prompt: "選択中の差分ブロックにコメントを保存する。",
      ignoreFocusOut: true,
      validateInput: (value) => value.trim() ? undefined : "コメント本文を入力する。",
    });
    if (body === undefined) return false;
    await bridge.request({ action: "add", diffId, body });
    return true;
  }
  if (message.action === "status") {
    const comments = await bridge.request({ action: "comments", diffId });
    if (!comments.length) {
      vscode.window.showInformationMessage("選択中の差分にはコメントがない。");
      return false;
    }
    const selected = await vscode.window.showQuickPick(comments.map((comment) => ({
      label: comment.body,
      description: comment.status === "open" ? "解決済みにする" : "未解決へ戻す",
      detail: comment.author || undefined,
      comment,
    })), { placeHolder: "状態を変更するコメントを選ぶ" });
    if (!selected) return false;
    await bridge.request({
      action: "status", diffId,
      commentId: selected.comment.id, resolved: selected.comment.status === "open",
    });
    return true;
  }
  return false;
}

/** PythonプロセスのJSON行応答と、タブ終了時の解放を管理する。 */
class ReviewProcess {
  /** pythonで引数argsと作業ディレクトリcwdを使い、専用子プロセスを起動する。 */
  constructor(python, args, cwd) {
    this.pending = new Map();
    this.nextId = 0;
    this.failure = null;
    // VS Codeの起動元で使われたGitの作業ツリーや一時的なコマンド設定を引き継がない。
    const overrides = /^(GIT_(DIR|COMMON_DIR|WORK_TREE|INDEX_FILE|PREFIX|CEILING_DIRECTORIES|CONFIG_COUNT|CONFIG_PARAMETERS)|GIT_CONFIG_(KEY|VALUE)_\d+)$/i;
    const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !overrides.test(name)));
    this.child = spawn(python, args, { cwd, env, windowsHide: true, stdio: ["pipe", "pipe", "pipe"] });
    const reader = readline.createInterface({ input: this.child.stdout });
    reader.on("line", (line) => {
      try {
        const result = JSON.parse(line);
        const request = this.pending.get(result.id);
        if (!request) return;
        this.pending.delete(result.id);
        if (typeof result.error === "string") request.reject(new Error(result.error));
        else request.resolve(result.result);
      } catch {
        this.fail(new Error("Pythonから不正な比較応答を受信した。"));
        this.close();
      }
    });
    this.child.stderr.resume();
    this.child.on("error", (error) => this.fail(new Error("Pythonを起動できない。 " + error.message)));
    this.child.stdin.on("error", (error) => this.fail(error));
    this.finished = new Promise((resolve) => {
      this.child.once("close", () => {
        reader.close();
        this.fail(new Error("Pythonの比較処理が終了した。"));
        resolve();
      });
    });
  }

  /** payloadを標準入力へ1行送信し、対応するIDの応答が届くまで待つ。 */
  request(payload) {
    if (this.failure) return Promise.reject(this.failure);
    const id = ++this.nextId;
    const line = JSON.stringify({ ...payload, id }) + "\n";
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.child.stdin.write(line);
    });
  }

  /** errorを保留中の操作へ伝え、以降の要求を停止する。 */
  fail(error) {
    this.failure ??= error;
    for (const { reject } of this.pending.values()) reject(this.failure);
    this.pending.clear();
  }

  /** 標準入力を閉じ、Pythonに比較スナップショットを回収させる。 */
  close() {
    this.fail(new Error("比較タブを閉じた。"));
    this.child.stdin.end();
  }
}

module.exports = { activate };
