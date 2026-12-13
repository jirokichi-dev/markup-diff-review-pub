/** 配布する拡張ファイルを一時ディレクトリへ配置し、固定版のvsceで梱包する。 */
"use strict";

const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "../..");
const dist = path.join(root, "dist");

/** stageへ実行ファイルを配置し、VSIXの対象platform名を返す。 */
function stageRuntime(stage) {
  const target = process.platform + "-" + process.arch;
  const binaries = {
    "darwin-arm64": "markup-diff-review-vscode-macos-arm64",
    "darwin-x64": "markup-diff-review-vscode-macos-x64",
    "win32-x64": "markup-diff-review-vscode-windows-x64.exe",
  };
  if (!Object.hasOwn(binaries, target)) {
    throw new Error("VSIX比較ランタイムのビルド対象外である: " + target);
  }
  const binary = path.join(dist, binaries[target]);
  if (!fs.existsSync(binary)) {
    throw new Error("先に build-exe の --vscode-bridge を実行する: " + binary);
  }
  const probe = spawnSync(binary, ["--protocol-version"], {
    // 初回の署名確認と単一実行ファイルの展開を待つ。
    cwd: stage, encoding: "utf8", timeout: 120_000, windowsHide: true,
  });
  if (probe.status !== 0 || probe.stdout.trim() !== "1") {
    const reason = probe.error?.message || probe.stderr?.trim() || "プロトコル版が一致しない。";
    throw new Error("比較実行ファイルを確認できない。 " + reason);
  }
  const runtime = path.join(stage, "runtime");
  fs.mkdirSync(runtime);
  const destination = path.join(
    runtime, "markup-diff-review-vscode" + (target === "win32-x64" ? ".exe" : ""),
  );
  fs.copyFileSync(binary, destination);
  if (process.platform !== "win32") fs.chmodSync(destination, 0o755);
  return target;
}

/** argsの構成に従ってVSIXをdistへ生成する。 */
function packageExtension(args) {
  const withRuntime = args.length === 1 && args[0] === "--with-runtime";
  if (args.length && !withRuntime) {
    throw new Error("使用法: npm run package-vsix -- [--with-runtime]");
  }
  const stage = fs.mkdtempSync(path.join(os.tmpdir(), "markup-diff-review-vsix-"));
  try {
    fs.mkdirSync(dist, { recursive: true });
    fs.mkdirSync(path.join(stage, "media"));
    const extensionFiles = ["README.md", "extension.js", "bridge.py", "media/review.css", "media/review.js"];
    for (const file of extensionFiles) {
      fs.copyFileSync(path.join(__dirname, file), path.join(stage, file));
    }
    fs.copyFileSync(path.join(root, "LICENSE"), path.join(stage, "LICENSE"));
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "package.json"), "utf8"));
    delete manifest.scripts;
    manifest.files = ["LICENSE", ...extensionFiles];
    const targetArgs = [];
    if (withRuntime) {
      targetArgs.push("--target", stageRuntime(stage));
      manifest.files.push("runtime/**");
    }
    fs.writeFileSync(path.join(stage, "package.json"), JSON.stringify(manifest, null, 2) + "\n");
    const result = spawnSync(process.execPath, [
      process.env.npm_execpath, "exec", "--yes", "--package=@vscode/vsce@3.7.1", "--",
      "vsce", "package", "--no-dependencies", "--allow-missing-repository", "--out", dist,
      ...targetArgs,
    ], { cwd: stage, stdio: "inherit", windowsHide: true });
    if (result.error) throw result.error;
    if (result.status !== 0) throw new Error("VSIXの生成に失敗した。");
  } finally {
    fs.rmSync(stage, { recursive: true, force: true });
  }
}

try {
  packageExtension(process.argv.slice(2));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
