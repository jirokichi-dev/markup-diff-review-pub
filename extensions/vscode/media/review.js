/** 既存差分画面の選択と、VS Code上のページ遷移・コメント操作を接続する。 */
"use strict";

const vscodeReview = acquireVsCodeApi();
const vscodeDetailIds = Array.from(new Set(
  Array.from(document.querySelectorAll("[data-diff-target][data-diff-id]"))
    .map((target) => target.dataset.diffId),
));
const vscodeOriginalTargets = Array.from(document.querySelectorAll("[data-original-comment-template]"));
const vscodeSavedDiff = decodeURIComponent(document.documentElement.dataset.vscodeDiffSelection || "");

const vscodeInitialIndex = vscodeOriginalTargets.length
  ? vscodeOriginalTargets.find((target) => target.dataset.originalDiffId === vscodeSavedDiff)?.dataset.originalTargetIndex
  : vscodeDetailIds.indexOf(vscodeSavedDiff) + 1;
if (vscodeOriginalTargets.length || vscodeDetailIds.length) {
  const url = new URL(window.location.href);
  url.hash = "diff-target-" + (vscodeInitialIndex || 1);
  history.replaceState(null, "", url);
}

/** 既存画面の選択位置から正規差分IDを取得する。 */
function selectedReviewDiff() {
  const fragment = window.location.hash.match(/^#diff-target-([1-9]\d*)$/);
  if (!fragment) return "";
  if (vscodeOriginalTargets.length) {
    return vscodeOriginalTargets.find(
      (target) => target.dataset.originalTargetIndex === fragment[1],
    )?.dataset.originalDiffId || "";
  }
  return document.getElementById("diff-target-" + fragment[1])?.dataset.diffId || "";
}

/** コメント操作の可否を、選択中の差分と同期する。 */
function updateReviewActions() {
  const disabled = !selectedReviewDiff();
  for (const button of document.querySelectorAll("[data-vscode-comment]")) {
    button.disabled = disabled;
  }
}

window.addEventListener("DOMContentLoaded", () => {
  updateReviewActions();
  const position = document.querySelector(
    "[data-original-navigation-position], [data-diff-navigation-position]",
  );
  if (position) {
    new MutationObserver(updateReviewActions).observe(position, {
      childList: true, characterData: true, subtree: true,
    });
  }
});

document.addEventListener("click", (event) => {
  if (!(event.target instanceof Element)) return;
  const link = event.target.closest("[data-vscode-review-view]");
  const button = event.target.closest("[data-vscode-comment]");
  const diffId = selectedReviewDiff();
  if (link) {
    event.preventDefault();
    vscodeReview.postMessage({ action: "view", view: link.dataset.vscodeReviewView, diffId });
  } else if (button && diffId) {
    vscodeReview.postMessage({ action: button.dataset.vscodeComment, diffId });
  }
});
