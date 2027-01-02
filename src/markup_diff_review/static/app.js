const folderButtons = document.querySelectorAll("[data-folder-target]");
const fileButtons = document.querySelectorAll("[data-file-target]");
const comparisonModeInputs = document.querySelectorAll('input[name="comparison_mode"]');
const comparisonModePanels = document.querySelectorAll("[data-mode-panel]");
const folderMessage = document.querySelector("[data-folder-message]");
const compareForm = document.querySelector("[data-compare-form]");
const compareButton = document.querySelector("[data-compare-button]");
const compareMessage = document.querySelector("[data-compare-message]");
const comparisonRequestIdPattern = /^[A-Za-z0-9_-]{16,128}$/;

// フィルターの通常GET送信中は比較結果が返るまで状態を通知する。
const statusFilterForm = document.querySelector("[data-status-filter-form]");
const statusFilterButton = document.querySelector("[data-status-filter-button]");
const statusFilterMessage = document.querySelector("[data-status-filter-message]");

if (statusFilterForm instanceof HTMLFormElement &&
    statusFilterButton instanceof HTMLButtonElement &&
    statusFilterMessage instanceof HTMLElement) {
  const setStatusFilterProcessing = (processing) => {
    statusFilterForm.setAttribute("aria-busy", String(processing));
    statusFilterButton.disabled = processing;
    statusFilterButton.textContent = processing
      ? statusFilterButton.dataset.processingLabel
      : statusFilterButton.dataset.defaultLabel;
    statusFilterMessage.textContent = processing
      ? statusFilterMessage.dataset.processingMessage
      : "";
  };

  statusFilterForm.addEventListener("submit", (event) => {
    if (statusFilterForm.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    setStatusFilterProcessing(true);
  });

  // 戻る・進む操作で保存されたDOMを復元した場合も再適用できるようにする。
  window.addEventListener("pageshow", () => setStatusFilterProcessing(false));
}

function updateComparisonMode() {
  const selected = document.querySelector('input[name="comparison_mode"]:checked');
  const mode = selected instanceof HTMLInputElement ? selected.value : "generated_sites";
  for (const panel of comparisonModePanels) {
    if (!(panel instanceof HTMLElement)) {
      continue;
    }
    const active = panel.dataset.modePanel === mode;
    panel.hidden = !active;
    for (const input of panel.querySelectorAll("input")) {
      if (input instanceof HTMLInputElement) {
        input.disabled = !active;
      }
    }
  }
  if (compareMessage instanceof HTMLElement) {
    compareMessage.dataset.processingMessage = _("比較ジョブを開始しています。");
  }
}

for (const input of comparisonModeInputs) {
  input.addEventListener("change", updateComparisonMode);
}
updateComparisonMode();

function showFolderMessage(message) {
  if (!(folderMessage instanceof HTMLElement)) {
    return;
  }
  folderMessage.textContent = message;
  folderMessage.hidden = !message;
}

function showCompareMessage(message) {
  if (!(compareMessage instanceof HTMLElement)) {
    return;
  }
  compareMessage.textContent = message;
  compareMessage.hidden = !message;
}

function setCompareProcessing(isProcessing) {
  const processingMessage =
    compareMessage instanceof HTMLElement
      ? compareMessage.dataset.processingMessage || _("比較を実行しています。")
      : _("比較を実行しています。");

  if (compareForm instanceof HTMLFormElement) {
    compareForm.dataset.processing = isProcessing ? "true" : "false";
    compareForm.setAttribute("aria-busy", isProcessing ? "true" : "false");
  }
  if (compareButton instanceof HTMLButtonElement) {
    compareButton.disabled = isProcessing;
    compareButton.textContent = isProcessing
      ? compareButton.dataset.processingLabel || _("比較中")
      : compareButton.dataset.defaultLabel || _("比較");
  }
  showCompareMessage(isProcessing ? processingMessage : "");
}

function comparisonRequestId() {
  if (typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const randomValues = crypto.getRandomValues(new Uint32Array(4));
  return Array.from(randomValues, (value) => value.toString(16).padStart(8, "0")).join("-");
}

function comparisonFormSignature(formData) {
  const values = new URLSearchParams();
  for (const [name, value] of formData.entries()) {
    if (typeof value === "string" && name !== "request_id") {
      values.append(name, value);
    }
  }
  return values.toString();
}

function pendingComparisonRequest(signature) {
  try {
    const stored = sessionStorage.getItem("markup-diff-review-pending-comparison");
    if (stored) {
      const parsed = JSON.parse(stored);
      if (
        parsed.signature === signature &&
        typeof parsed.requestId === "string" &&
        comparisonRequestIdPattern.test(parsed.requestId)
      ) {
        return parsed.requestId;
      }
      sessionStorage.removeItem("markup-diff-review-pending-comparison");
    }
  } catch {
    // 利用できないstorageは冪等性の必須条件にせず、同一submit内のIDを使用する。
  }
  return null;
}

function storePendingComparisonRequest(requestId, signature) {
  try {
    sessionStorage.setItem(
      "markup-diff-review-pending-comparison",
      JSON.stringify({ requestId, signature }),
    );
  } catch {
    // private modeなどでstorageを利用できない場合も比較自体は継続する。
  }
}

function clearPendingComparisonRequest() {
  try {
    sessionStorage.removeItem("markup-diff-review-pending-comparison");
  } catch {
    // storageが利用できない場合は削除も不要である。
  }
}

async function postComparisonJob(formData) {
  let lastError = null;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      return await fetch("/comparison-jobs", {
        method: "POST",
        body: new URLSearchParams(formData),
        headers: { Accept: "application/json" },
      });
    } catch (error) {
      lastError = error;
    }
  }
  throw lastError;
}

// 比較開始要求に一つのrequest IDを付け、連続submitと通信再試行を冪等にする。
if (compareForm instanceof HTMLFormElement) {
  let compareSubmitting = false;

  compareForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (compareSubmitting) {
      return;
    }
    compareSubmitting = true;
    setCompareProcessing(true);
    const formData = new FormData(compareForm);
    const signature = comparisonFormSignature(formData);
    const requestId = pendingComparisonRequest(signature) || comparisonRequestId();
    formData.set("request_id", requestId);
    storePendingComparisonRequest(requestId, signature);
    let navigating = false;
    let failureMessage = "";
    try {
      const response = await postComparisonJob(formData);
      const result = await response.json();
      if (!response.ok) {
        clearPendingComparisonRequest();
        failureMessage = result.error || _("比較ジョブを開始できませんでした。");
        return;
      }
      if (typeof result.progress_url !== "string") {
        clearPendingComparisonRequest();
        failureMessage = _("比較進捗画面を開けませんでした。");
        return;
      }
      clearPendingComparisonRequest();
      navigating = true;
      window.location.assign(result.progress_url);
    } catch {
      failureMessage =
        _("比較ジョブの開始を確認できませんでした。同じ条件で再度「比較」を実行してください。");
    } finally {
      if (!navigating) {
        compareSubmitting = false;
        setCompareProcessing(false);
        showCompareMessage(failureMessage);
      }
    }
  });

  window.addEventListener("pageshow", () => {
    compareSubmitting = false;
    setCompareProcessing(false);
  });
}

const progressPanel = document.querySelector("[data-comparison-progress]");
const progressInitial = document.querySelector("[data-progress-initial]");

if (progressPanel instanceof HTMLElement) {
  const progressSpinner = progressPanel.querySelector("[data-progress-spinner]");
  const progressMode = progressPanel.querySelector("[data-progress-mode]");
  const progressTitle = progressPanel.querySelector("[data-progress-title]");
  const progressElapsed = progressPanel.querySelector("[data-progress-elapsed]");
  const progressPosition = progressPanel.querySelector("[data-progress-position]");
  const progressSteps = progressPanel.querySelector("[data-progress-steps]");
  const progressUnits = progressPanel.querySelector("[data-progress-units]");
  const progressUnitCount = progressPanel.querySelector("[data-progress-unit-count]");
  const progressUnitBar = progressPanel.querySelector("[data-progress-unit-bar]");
  const progressIndeterminate = progressPanel.querySelector(
    "[data-progress-indeterminate]",
  );
  const progressLive = progressPanel.querySelector("[data-progress-live]");
  const progressMessage = progressPanel.querySelector("[data-progress-message]");
  const progressCancel = progressPanel.querySelector("[data-progress-cancel]");
  const progressRetry = progressPanel.querySelector("[data-progress-retry]");
  const stateUrl = progressPanel.dataset.stateUrl || "";
  const cancelUrl = progressPanel.dataset.cancelUrl || "";
  let currentProgress = null;
  let liveStepKey = "";
  let elapsedBase = 0;
  let elapsedObservedAt = performance.now();
  let pollTimer = null;

  function progressIsActive(job) {
    return job.status === "queued" || job.status === "running";
  }

  function showProgressMessage(message) {
    if (!(progressMessage instanceof HTMLElement)) {
      return;
    }
    progressMessage.textContent = message;
    progressMessage.hidden = !message;
  }

  function appendFailureDetail(list, label, value) {
    const item = document.createElement("div");
    const term = document.createElement("dt");
    term.textContent = label;
    const description = document.createElement("dd");
    description.textContent = value;
    item.append(term, description);
    list.append(item);
  }

  function showProgressFailure(job) {
    if (!(progressMessage instanceof HTMLElement)) {
      return;
    }
    const failure = job.failure || {};
    const summary = document.createElement("p");
    summary.className = "progress-failure-summary";
    summary.textContent =
      failure.summary || _("比較中に予期しないエラーが発生しました。");

    const details = document.createElement("dl");
    details.className = "progress-failure-details";
    appendFailureDetail(
      details,
      _("失敗工程"),
      failure.step_name || job.step_name || _("比較処理"),
    );
    appendFailureDetail(details, _("対象ページ"), failure.target_page || _("特定前"));
    appendFailureDetail(
      details,
      _("比較側"),
      failure.comparison_side_label || _("特定できない"),
    );
    appendFailureDetail(details, _("処理"), failure.operation || _("比較処理"));
    appendFailureDetail(
      details,
      _("原因"),
      failure.cause || _("比較処理を完了できませんでした。"),
    );
    appendFailureDetail(
      details,
      _("推奨操作"),
      failure.action || _("エラーIDでログを確認してから再実行してください。"),
    );
    appendFailureDetail(
      details,
      _("エラーID"),
      failure.error_id || _("発行されていません"),
    );
    progressMessage.replaceChildren(summary, details);
    progressMessage.hidden = false;
  }

  function updateProgressElapsed() {
    if (!(progressElapsed instanceof HTMLElement) || currentProgress === null) {
      return;
    }
    const additional = progressIsActive(currentProgress)
      ? (performance.now() - elapsedObservedAt) / 1000
      : 0;
    progressElapsed.textContent = _("%(seconds)s秒", { seconds: Math.max(0, Math.floor(elapsedBase + additional)) });
  }

  function updateProgressSteps(job) {
    if (!(progressSteps instanceof HTMLOListElement)) {
      return;
    }
    const fragment = document.createDocumentFragment();
    for (const [index, name] of job.step_names.entries()) {
      const number = index + 1;
      const item = document.createElement("li");
      const label = document.createElement("span");
      const state = number < job.step_number
        ? "complete"
        : number === job.step_number ? "current" : "pending";
      const stepStateLabel = { complete: _("完了"), current: _("実行中"), pending: _("未開始") }[state];
      item.className = "progress-step progress-step-" + state;
      if (number === job.step_number) {
        item.setAttribute("aria-current", "step");
      }
      label.textContent = `${number}. ${name}`;
      item.append(label);
      const stateLabel = document.createElement("span");
      stateLabel.className = "progress-step-state";
      stateLabel.textContent = stepStateLabel;
      item.append(stateLabel);
      fragment.append(item);
    }
    progressSteps.replaceChildren(fragment);
  }

  function finishProgress(job) {
    if (progressSpinner instanceof HTMLElement) {
      progressSpinner.hidden = true;
    }
    if (progressCancel instanceof HTMLButtonElement) {
      progressCancel.hidden = true;
    }
    if (progressRetry instanceof HTMLAnchorElement) {
      progressRetry.href = job.retry_url || "/";
      progressRetry.hidden = false;
    }
    if (job.status === "failed") {
      showProgressFailure(job);
    } else if (job.status === "cancelled") {
      showProgressMessage(job.error || _("比較を中止しました。"));
    }
  }

  function renderProgress(job) {
    currentProgress = job;
    elapsedBase = Number(job.elapsed_seconds) || 0;
    elapsedObservedAt = performance.now();
    updateProgressElapsed();
    const active = progressIsActive(job);
    progressPanel.setAttribute("aria-busy", active ? "true" : "false");
    if (progressMode instanceof HTMLElement) {
      progressMode.textContent = job.comparison_mode_label || _("比較ジョブ");
    }
    const title =
      job.status === "queued" ? _("開始を待っています") : job.step_name || _("比較処理");
    if (progressTitle instanceof HTMLElement) {
      progressTitle.textContent = title;
    }
    if (progressPosition instanceof HTMLElement) {
      progressPosition.textContent = job.step_number
        ? _("%(total)s工程中%(position)s工程目", { total: job.total_steps, position: job.step_number })
        : _("開始待ち");
    }
    updateProgressSteps(job);

    const hasTotal = Number.isInteger(job.total_units) && job.total_units >= 0;
    if (progressUnits instanceof HTMLElement) {
      progressUnits.hidden = !active || !hasTotal;
    }
    if (progressIndeterminate instanceof HTMLElement) {
      progressIndeterminate.hidden = !active || hasTotal;
    }
    if (hasTotal) {
      const completed = Math.max(0, Number(job.completed_units) || 0);
      const total = job.total_units;
      if (progressUnitCount instanceof HTMLElement) {
        progressUnitCount.textContent =
          total === 0 ? _("0 / 0（対象なし）") : `${completed} / ${total}`;
      }
      if (progressUnitBar instanceof HTMLProgressElement) {
        progressUnitBar.max = Math.max(total, 1);
        progressUnitBar.value = Math.min(completed, total);
        progressUnitBar.setAttribute(
          "aria-label",
          total === 0 ? _("工程内進捗 対象なし") : _("工程内進捗 %(completed)s / %(total)s", { completed, total }),
        );
      }
    }

    const nextLiveStepKey = `${job.status}:${job.step_number}:${job.step_name}`;
    if (progressLive instanceof HTMLElement && nextLiveStepKey !== liveStepKey) {
      progressLive.textContent = active
        ? _("%(total)s工程中%(position)s工程目、%(title)s", { total: job.total_steps, position: job.step_number || 1, title })
        : title;
      liveStepKey = nextLiveStepKey;
    }
    if (progressCancel instanceof HTMLButtonElement) {
      progressCancel.disabled = Boolean(job.cancel_requested);
      progressCancel.textContent = job.cancel_requested
        ? _("比較を中止しています")
        : _("比較を中止");
    }
    if (job.status === "completed" && typeof job.result_url === "string") {
      window.location.replace(job.result_url);
      return false;
    }
    if (!active) {
      finishProgress(job);
      return false;
    }
    showProgressMessage("");
    return true;
  }

  function showExpiredProgress(message) {
    progressPanel.setAttribute("aria-busy", "false");
    if (progressSpinner instanceof HTMLElement) {
      progressSpinner.hidden = true;
    }
    if (progressTitle instanceof HTMLElement) {
      progressTitle.textContent = _("比較ジョブを確認できません");
    }
    if (progressCancel instanceof HTMLButtonElement) {
      progressCancel.hidden = true;
    }
    if (progressRetry instanceof HTMLAnchorElement) {
      progressRetry.href = "/";
      progressRetry.hidden = false;
    }
    if (progressIndeterminate instanceof HTMLElement) {
      progressIndeterminate.hidden = true;
    }
    showProgressMessage(
      message ||
        _("この比較ジョブは存在しないか期限切れです。比較条件を入力して再度実行してください。"),
    );
  }

  async function pollProgress() {
    try {
      const response = await fetch(stateUrl, { headers: { Accept: "application/json" } });
      const job = await response.json();
      if (response.status === 404) {
        showExpiredProgress(job.error);
        return;
      }
      if (!response.ok) {
        throw new Error("comparison job state request failed");
      }
      if (!renderProgress(job)) {
        return;
      }
    } catch {
      showProgressMessage(_("接続を確認しています。比較処理は中止されていません。"));
    }
    pollTimer = window.setTimeout(pollProgress, 750);
  }

  if (progressCancel instanceof HTMLButtonElement) {
    progressCancel.addEventListener("click", async () => {
      progressCancel.disabled = true;
      progressCancel.textContent = _("比較を中止しています");
      try {
        const response = await fetch(cancelUrl, {
          method: "POST",
          headers: { Accept: "application/json" },
        });
        const job = await response.json();
        if (response.status === 404) {
          showExpiredProgress(job.error);
          return;
        }
        if (!response.ok) {
          throw new Error("comparison job cancellation failed");
        }
        renderProgress(job);
      } catch {
        progressCancel.disabled = false;
        progressCancel.textContent = _("比較を中止");
        showProgressMessage(_("比較の中止を確認できませんでした。もう一度実行してください。"));
      }
    });
  }

  if (progressInitial instanceof HTMLScriptElement) {
    try {
      const initialJob = JSON.parse(progressInitial.textContent || "null");
      if (initialJob !== null) {
        renderProgress(initialJob);
      }
    } catch {
      showProgressMessage(_("初期進捗を読み取れなかったため、状態を再取得します。"));
    }
  }
  pollProgress();
  window.setInterval(updateProgressElapsed, 250);
  window.addEventListener("pagehide", () => {
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer);
    }
  });
}

for (const button of folderButtons) {
  button.addEventListener("click", async () => {
    const target = button.getAttribute("data-folder-target");
    if (!target) {
      return;
    }
    button.disabled = true;
    showFolderMessage(_("フォルダー選択を開いています。"));
    try {
      const response = await fetch(`/api/select-folder?target=${encodeURIComponent(target)}`);
      const result = await response.json();
      if (result.path) {
        const input = document.querySelector(`input[name="${target}"]`);
        if (input instanceof HTMLInputElement) {
          input.value = result.path;
        }
        showFolderMessage("");
      } else if (result.message) {
        showFolderMessage(result.message);
      } else {
        showFolderMessage("");
      }
    } catch {
      showFolderMessage(_("フォルダー選択でエラーが発生しました。パスを直接入力してください。"));
    } finally {
      button.disabled = false;
    }
  });
}

for (const button of fileButtons) {
  button.addEventListener("click", async () => {
    const target = button.getAttribute("data-file-target");
    if (!target) {
      return;
    }
    button.disabled = true;
    showFolderMessage(_("ファイル選択を開いています。"));
    try {
      const response = await fetch(`/api/select-file?target=${encodeURIComponent(target)}`);
      const result = await response.json();
      if (result.path) {
        const input = document.querySelector(`input[name="${target}"]`);
        if (input instanceof HTMLInputElement) {
          input.value = result.path;
        }
        showFolderMessage("");
      } else if (result.message) {
        showFolderMessage(result.message);
      } else {
        showFolderMessage("");
      }
    } catch {
      showFolderMessage(_("ファイル選択でエラーが発生しました。パスを直接入力してください。"));
    } finally {
      button.disabled = false;
    }
  });
}

// 差分詳細と動的に差し替わる元画面コメントの編集状態を同じ操作で管理する。
document.addEventListener("click", (event) => {
  const eventTarget = event.target;
  if (!(eventTarget instanceof Element)) {
    return;
  }
  const editButton = eventTarget.closest("[data-comment-edit]");
  const cancelButton = eventTarget.closest("[data-comment-edit-cancel]");
  const actionButton = editButton || cancelButton;
  const commentItem = actionButton?.closest("[data-comment-item]");
  if (!(commentItem instanceof HTMLElement)) {
    return;
  }
  const commentView = commentItem.querySelector("[data-comment-view]");
  const commentActions = commentItem.querySelector("[data-comment-actions]");
  const editForm = commentItem.querySelector("[data-comment-edit-form]");
  if (!(editForm instanceof HTMLFormElement)) {
    return;
  }
  const textarea = editForm.querySelector('textarea[name="body"]');
  if (editButton) {
    editForm.reset();
    editForm.hidden = false;
    if (commentView instanceof HTMLElement) {
      commentView.hidden = true;
    }
    if (commentActions instanceof HTMLElement) {
      commentActions.hidden = true;
    }
    if (textarea instanceof HTMLTextAreaElement) {
      textarea.focus();
      textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    }
    return;
  }
  editForm.reset();
  editForm.hidden = true;
  if (commentView instanceof HTMLElement) {
    commentView.hidden = false;
  }
  if (commentActions instanceof HTMLElement) {
    commentActions.hidden = false;
  }
});

// 削除はブラウザーの明示確認を通過したフォームだけ送信する。
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (
    form instanceof HTMLFormElement &&
    form.matches("[data-comment-delete-form]") &&
    !window.confirm(_("このコメントを削除する。よろしいですか？"))
  ) {
    event.preventDefault();
  }
});

const diffNavigation = document.querySelector("[data-diff-navigation]");

// 差分IDをDOMのidへ露出せず、現在の表示順から安全な移動用アンカーを作る。
if (diffNavigation instanceof HTMLElement) {
  const rail = diffNavigation.querySelector("[data-diff-navigation-rail]");
  const positionOutput = diffNavigation.querySelector(
    "[data-diff-navigation-position]",
  );
  const liveRegion = diffNavigation.querySelector("[data-diff-navigation-live]");
  const firstButton = diffNavigation.querySelector(
    '[data-diff-navigation-action="first"]',
  );
  const previousButton = diffNavigation.querySelector(
    '[data-diff-navigation-action="previous"]',
  );
  const nextButton = diffNavigation.querySelector(
    '[data-diff-navigation-action="next"]',
  );
  const statusLabels = {
    added: _("追加"),
    deleted: _("削除"),
    changed: _("変更"),
  };
  const seenDiffIds = new Set();
  const targets = [];
  const targetByDiffId = new Map();

  for (const candidate of document.querySelectorAll(
    "[data-diff-target][data-diff-id]",
  )) {
    if (!(candidate instanceof HTMLElement)) {
      continue;
    }
    const diffId = candidate.dataset.diffId;
    if (!diffId || seenDiffIds.has(diffId)) {
      continue;
    }
    seenDiffIds.add(diffId);
    const position = targets.length + 1;
    candidate.id = `diff-target-${position}`;
    candidate.tabIndex = -1;
    candidate.dataset.diffPosition = String(position);
    candidate.setAttribute(
      "aria-label",
      _("%(position)s件目の%(status)s差分、%(context)s、コメント%(comments)s件", { position, status: statusLabels[candidate.dataset.diffStatus] || _("変更"), context: contextLabel(candidate), comments: commentCount(candidate) }),
    );
    targets.push(candidate);
    targetByDiffId.set(diffId, candidate);
  }

  const expectedTotal = Number.parseInt(diffNavigation.dataset.diffTotal || "", 10);
  if (Number.isInteger(expectedTotal) && expectedTotal !== targets.length) {
    diffNavigation.dataset.diffCountMismatch = "true";
  }

  const markerButtons = [];
  let currentIndex = -1;

  function statusLabel(target) {
    return statusLabels[target.dataset.diffStatus] || _("変更");
  }

  function contextLabel(target) {
    return target.dataset.diffContext || _("位置情報なし");
  }

  // テンプレート由来の件数だけを受け入れ、不正な値は安全な0件表示へ戻す。
  function commentCount(target) {
    const value = Number.parseInt(target.dataset.diffCommentCount || "", 10);
    return Number.isInteger(value) && value >= 0 ? value : 0;
  }

  function updateFragmentLinks(anchor) {
    for (const link of document.querySelectorAll("[data-preserve-diff-fragment]")) {
      if (!(link instanceof HTMLAnchorElement)) {
        continue;
      }
      const url = new URL(link.href, window.location.href);
      url.hash = anchor;
      link.href = `${url.pathname}${url.search}${url.hash}`;
    }
  }

  function updateNavigationState() {
    const total = targets.length;
    if (positionOutput instanceof HTMLOutputElement) {
      positionOutput.textContent =
        total === 0
          ? "0 / 0"
          : currentIndex < 0
            ? _("未選択 / %(total)s", { total })
            : `${currentIndex + 1} / ${total}`;
    }
    if (firstButton instanceof HTMLButtonElement) {
      firstButton.disabled = total === 0 || currentIndex === 0;
    }
    if (previousButton instanceof HTMLButtonElement) {
      previousButton.disabled = currentIndex <= 0;
    }
    if (nextButton instanceof HTMLButtonElement) {
      nextButton.disabled = total === 0 || currentIndex === total - 1;
    }
  }

  function selectTarget(index, options = {}) {
    if (index < 0 || index >= targets.length) {
      return;
    }
    const target = targets[index];
    for (const candidate of targets) {
      candidate.classList.remove("diff-navigation-current");
      candidate.removeAttribute("aria-current");
    }
    for (const [markerIndex, marker] of markerButtons.entries()) {
      if (markerIndex === index) {
        marker.setAttribute("aria-current", "location");
      } else {
        marker.removeAttribute("aria-current");
      }
    }
    currentIndex = index;
    target.classList.add("diff-navigation-current");
    target.setAttribute("aria-current", "location");
    updateNavigationState();

    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    target.scrollIntoView({
      behavior: reducedMotion ? "auto" : "smooth",
      block: "center",
    });
    target.focus({ preventScroll: true });

    if (options.updateFragment !== false) {
      const url = `${window.location.pathname}${window.location.search}#${target.id}`;
      window.history.replaceState(null, "", url);
    }
    updateFragmentLinks(target.id);
    if (liveRegion instanceof HTMLElement) {
      liveRegion.textContent = _("%(position)s / %(total)s、%(value3)s差分、%(context)s、コメント%(comments)s件を選択", { position: index + 1, total: targets.length, value3: statusLabel(target), context: contextLabel(target), comments: commentCount(target) });
    }
  }

  if (rail instanceof HTMLOListElement) {
    const fragment = document.createDocumentFragment();
    for (const [index, target] of targets.entries()) {
      const item = document.createElement("li");
      item.className = "diff-navigation-marker-item";
      const button = document.createElement("button");
      const position = index + 1;
      const label = statusLabel(target);
      const count = commentCount(target);
      button.type = "button";
      button.className = `diff-navigation-marker diff-navigation-marker-${target.dataset.diffStatus || "changed"}`;
      button.setAttribute(
        "aria-label",
        _("%(position)s / %(total)s、%(label)s差分、%(context)s、コメント%(value5)s件へ移動", { position, total: targets.length, label, context: contextLabel(target), value5: count }),
      );

      const symbol = document.createElement("span");
      symbol.className = "diff-navigation-marker-symbol";
      symbol.setAttribute("aria-hidden", "true");
      const text = document.createElement("span");
      text.className = "diff-navigation-marker-text";
      text.textContent = `${position} ${label}（${count}）`;
      const context = document.createElement("span");
      context.className = "diff-navigation-marker-context";
      context.textContent = contextLabel(target);
      button.append(symbol, text, context);
      button.addEventListener("click", () => selectTarget(index));
      markerButtons.push(button);
      item.append(button);
      fragment.append(item);
    }
    rail.replaceChildren(fragment);
  }

  if (firstButton instanceof HTMLButtonElement) {
    firstButton.addEventListener("click", () => selectTarget(0));
  }
  if (previousButton instanceof HTMLButtonElement) {
    previousButton.addEventListener("click", () => selectTarget(currentIndex - 1));
  }
  if (nextButton instanceof HTMLButtonElement) {
    nextButton.addEventListener("click", () =>
      selectTarget(currentIndex < 0 ? 0 : currentIndex + 1),
    );
  }

  for (const form of document.querySelectorAll(
    ".comment-form, [data-comment-context-form]",
  )) {
    form.addEventListener("submit", () => {
      if (!(form instanceof HTMLFormElement)) {
        return;
      }
      const diffIdInput = form.querySelector('input[name="diff_block_id"]');
      const returnInput = form.querySelector("[data-diff-return-fragment]");
      if (
        diffIdInput instanceof HTMLInputElement &&
        returnInput instanceof HTMLInputElement
      ) {
        returnInput.value = targetByDiffId.get(diffIdInput.value)?.id || "";
      }
    });
  }

  updateNavigationState();
  const initialFragment = window.location.hash.slice(1);
  const initialIndex = targets.findIndex((target) => target.id === initialFragment);
  if (initialIndex >= 0) {
    selectTarget(initialIndex, { updateFragment: false });
  }
}

// 強調対象だけを差し替え、操作中の差分ナビゲーションとコメントフォームを保持する。
const japaneseInlineToggle = document.querySelector("[data-japanese-inline-toggle]");
if (japaneseInlineToggle instanceof HTMLAnchorElement) {
  const output = document.querySelector("[data-japanese-inline-status]");
  let changing = false;
  japaneseInlineToggle.addEventListener("click", async (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (changing) return;
    changing = true;
    japaneseInlineToggle.setAttribute("aria-busy", "true");
    if (output) output.textContent = _("強調範囲を計算中");
    try {
      const target = new URL(japaneseInlineToggle.href);
      const response = await fetch(target);
      if (!response.ok) throw new Error("inline diff unavailable");
      const next = new DOMParser().parseFromString(await response.text(), "text/html");
      const targets = document.querySelectorAll("[data-japanese-inline-text]");
      const replacements = next.querySelectorAll("[data-japanese-inline-text]");
      const nextToggle = next.querySelector("[data-japanese-inline-toggle]");
      if (
        targets.length !== replacements.length ||
        !nextToggle ||
        Array.from(targets).some((node, index) => node.textContent !== replacements[index].textContent)
      ) {
        throw new Error("inline diff targets changed");
      }
      targets.forEach((node, index) => {
        node.replaceChildren(...replacements[index].childNodes);
      });

      const value = target.searchParams.get("japanese_inline") || "";
      const path = target.searchParams.get("page_path");
      for (const link of document.querySelectorAll("a[href]")) {
        const url = new URL(link.href, window.location.href);
        if (
          url.origin === window.location.origin &&
          ["/page", "/page/original-compare"].includes(url.pathname) &&
          url.searchParams.get("page_path") === path
        ) {
          if (value) url.searchParams.set("japanese_inline", value);
          else url.searchParams.delete("japanese_inline");
          link.href = url.href;
        }
      }
      document.querySelectorAll('input[name="japanese_inline"]').forEach((input) => {
        input.value = value;
      });
      // 一覧とライセンス画面の復帰先も現在の表示へそろえる。
      for (const selector of ["[data-japanese-inline-list-link]", ".oss-license-link"]) {
        const link = document.querySelector(selector);
        const nextHref = next.querySelector(selector)?.getAttribute("href");
        if (link instanceof HTMLAnchorElement && nextHref) link.href = nextHref;
      }
      const fragment = window.location.hash;
      const nextUrl = new URL(nextToggle.getAttribute("href"), window.location.href);
      nextUrl.hash = fragment;
      japaneseInlineToggle.href = nextUrl.href;
      japaneseInlineToggle.textContent = nextToggle.textContent;
      target.hash = fragment;
      history.replaceState(history.state, "", target);
      if (output) output.textContent = "";
    } catch {
      if (output) output.textContent = _("強調範囲を切り替えられなかった。");
    } finally {
      changing = false;
      japaneseInlineToggle.removeAttribute("aria-busy");
    }
  });
}

// ローカルWeb UIだけで保存し、連続切替の書き込み順を維持する。
let originalModeSave = Promise.resolve();
document.addEventListener("original-compare-mode-change", (event) => {
  const comparison = event.target;
  const mode = event.detail;
  if (!(comparison instanceof HTMLElement) || !comparison.matches("[data-original-compare]")) return;
  const status = comparison.querySelector("[data-original-mode-status]");
  originalModeSave = originalModeSave.then(async () => {
    try {
      const query = new URLSearchParams({ mode });
      const response = await fetch(`/settings/original-compare-mode?${query}`, {
        method: "PUT",
        keepalive: true,
      });
      if (!response.ok) throw new Error("mode not saved");
      if (status) status.textContent = "";
    } catch {
      if (status) status.textContent = _("元画面比較の表示モードを保存できなかった。");
    }
  });
});

// 返却JSONは選択中のコメントDBに対してだけローカルAPIへ送る。
const reviewResponseImport = document.querySelector("[data-review-response-import]");
if (reviewResponseImport instanceof HTMLFormElement) {
  const status = reviewResponseImport.querySelector("[data-review-import-status]");
  const fileInput = reviewResponseImport.querySelector('input[type="file"]');
  const submit = reviewResponseImport.querySelector('button[type="submit"]');
  const params = new URLSearchParams(location.search);
  if (params.has("review_response_applied")) {
    const applied = params.get("review_response_applied");
    const skipped = params.get("review_response_skipped");
    if (status && /^\d+$/.test(applied || "") && /^\d+$/.test(skipped || "")) {
      status.textContent = _("コメントJSONを取り込んだ（適用%(applied)s件、再取込%(skipped)s件）。", {applied, skipped});
      reviewResponseImport.closest("details").open = true;
    }
    params.delete("review_response_applied");
    params.delete("review_response_skipped");
    history.replaceState(null, "", `${location.pathname}?${params}${location.hash}`);
  }
  reviewResponseImport.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!(fileInput instanceof HTMLInputElement) || !fileInput.files?.length || !(submit instanceof HTMLButtonElement)) return;
    submit.disabled = true;
    if (status) status.textContent = _("コメントJSONを取り込み中");
    try {
      const query = new URLSearchParams({db_path: reviewResponseImport.dataset.dbPath || "", comparison_job: reviewResponseImport.dataset.comparisonJob || ""});
      const response = await fetch(`/review-response?${query}`, {method: "POST", headers: {"Content-Type": "application/json"}, body: fileInput.files[0]});
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || _("コメントJSONを取り込めません。"));
      const url = new URL(location.href);
      url.searchParams.set("review_response_applied", String(result.applied));
      url.searchParams.set("review_response_skipped", String(result.skipped));
      location.replace(url.href);
    } catch (error) {
      if (status) status.textContent = error.message;
      submit.disabled = false;
    }
  });
}

const originalCompare = document.querySelector("[data-original-compare]");

// sandbox内の元HTMLへ親画面から安全な表示状態、差分選択、コメントを接続する。
if (originalCompare instanceof HTMLElement) {
  const topbar = originalCompare.querySelector("[data-original-topbar]");
  const toolbar = originalCompare.querySelector("[data-original-toolbar]");
  const viewport = originalCompare.querySelector(".original-comparison-viewport");
  const enterFocus = originalCompare.querySelector("[data-original-focus-enter]");
  const exitFocus = originalCompare.querySelector("[data-original-focus-exit]");
  const focusActions = originalCompare.querySelector("[data-original-focus-actions]");
  const moreMenu = originalCompare.querySelector("[data-original-menu]");
  const menuButtons = originalCompare.querySelectorAll("[data-original-menu-open]");
  const menuClose = originalCompare.querySelector("[data-original-menu-close]");
  const offline = originalCompare.hasAttribute("data-original-offline");
  const toggle = originalCompare.querySelector("[data-original-highlight-toggle]");
  const stateLabel = originalCompare.querySelector("[data-original-highlight-state]");
  const reviewInfoToggle = originalCompare.querySelector(
    "[data-original-review-info-toggle]",
  );
  const reviewInfoState = originalCompare.querySelector(
    "[data-original-review-info-state]",
  );
  const reviewInfoPanel = originalCompare.querySelector(
    "[data-original-review-info]",
  );
  const reviewInfoInput = originalCompare.querySelector(
    "[data-original-review-info-input]",
  );
  const reviewInfoLinks = Array.from(
    document.querySelectorAll("[data-original-review-info-link]"),
  );
  const frames = Array.from(
    originalCompare.querySelectorAll("[data-original-diff-frame]"),
  );
  const reasonPanel = originalCompare.querySelector("[data-original-reason-panel]");
  const reasonEmpty = originalCompare.querySelector("[data-original-reason-empty]");
  const reasonContent = originalCompare.querySelector("[data-original-reason-content]");
  const reasonCurrent = originalCompare.querySelector("[data-original-reason-current]");
  const reasonStatus = originalCompare.querySelector("[data-original-reason-status]");
  const reasonList = originalCompare.querySelector("[data-original-reason-list]");
  const reasonTechnical = originalCompare.querySelector(
    "[data-original-reason-technical]",
  );
  const reasonTechnicalList = originalCompare.querySelector(
    "[data-original-reason-technical-list]",
  );
  const reasonDetailLinks = Array.from(
    document.querySelectorAll(
      "[data-original-detail-link], [data-original-reason-detail-link]",
    ),
  );
  const locationHost = originalCompare.querySelector("[data-original-location]");
  // 位置の全文は理由パネルと独立したモーダルへも同期する。
  const locationDetailHost = originalCompare.querySelector(
    "[data-original-location-detail]",
  );
  const locationDialog = originalCompare.querySelector(
    "[data-original-location-dialog]",
  );
  const locationOpeners = originalCompare.querySelectorAll("[data-original-location-open]");
  const locationClose = originalCompare.querySelector("[data-original-location-close]");
  const navigationFirst = originalCompare.querySelector(
    '[data-original-navigation-action="first"]',
  );
  const navigationPrevious = originalCompare.querySelector(
    '[data-original-navigation-action="previous"]',
  );
  const navigationNext = originalCompare.querySelector(
    '[data-original-navigation-action="next"]',
  );
  const navigationPosition = originalCompare.querySelector(
    "[data-original-navigation-position]",
  );
  const navigationId = originalCompare.querySelector("[data-original-navigation-id]");
  const navigationLocation = originalCompare.querySelector(
    "[data-original-navigation-location]",
  );
  const navigationLive = originalCompare.querySelector(
    "[data-original-navigation-live]",
  );
  const commentList = originalCompare.querySelector("[data-original-comment-list]");
  const commentCount = originalCompare.querySelector("[data-original-comment-count]");
  const commentForm = originalCompare.querySelector("[data-original-comment-form]");
  const commentDiffId = originalCompare.querySelector(
    "[data-original-comment-diff-id]",
  );
  const commentReturnFragment = originalCompare.querySelector(
    "[data-original-comment-return-fragment]",
  );
  const targetTemplates = Array.from(
    originalCompare.querySelectorAll("[data-original-comment-template]"),
  );
  const locationTemplatesByIndex = new Map(
    Array.from(
      originalCompare.querySelectorAll("[data-original-location-template]"),
    )
      .filter((template) => template instanceof HTMLTemplateElement)
      .map((template) => [
        Number.parseInt(template.dataset.originalTargetIndex || "", 10),
        template,
      ]),
  );
  const targets = targetTemplates
    .filter((template) => template instanceof HTMLTemplateElement)
    .map((template) => ({
      index: Number.parseInt(template.dataset.originalTargetIndex || "", 10),
      blockId: template.dataset.originalDiffId || "",
      status: template.dataset.originalDiffStatus || "changed",
      commentCount: Number.parseInt(template.dataset.originalCommentCount || "0", 10),
      locationTemplate: locationTemplatesByIndex.get(
        Number.parseInt(template.dataset.originalTargetIndex || "", 10),
      ),
      template,
    }))
    .filter(
      (target) =>
        Number.isInteger(target.index) && target.index > 0 && target.blockId !== "",
    )
    .sort((left, right) => left.index - right.index);
  const targetsByIndex = new Map(targets.map((target) => [target.index, target]));
  const emptySelectionMessage = targets.length
    ? _("差分を選択してください。")
    : _("表示対象の差分はない。");
  const frameElements = new Map();
  // 元DOMを包み直さず、範囲表示だけをiframeごとに管理する。
  const frameRegions = new Map();
  const frameScrollSpacers = new WeakMap();
  const statusLabels = { added: _("追加"), deleted: _("削除"), changed: _("変更") };
  let pageDetailUrl = originalCompare.dataset.pageDetailUrl || "";
  let highlightsVisible = true;
  // 非表示を既定とし、静的ZIPでもURLの明示的なONを復元する。
  const initialParams = new URLSearchParams(window.location.search);
  if (offline && initialParams.get("display_mode") === "unified") {
    pageDetailUrl = pageDetailUrl.replace(/-side-by-side\.html$/, "-unified.html");
  }
  const reviewInfoQuery = initialParams.get("review_info");
  let reviewInfoVisible =
    (reviewInfoQuery ?? originalCompare.dataset.reviewInfo) === "visible";
  let focusMode = (offline ? initialParams.get("original_mode") : originalCompare.dataset.originalSavedMode) === "focus";
  let originalFrameInset = 0;
  let menuTrigger = null;
  let locationTrigger = null;
  let selectedTargetIndex = null;

  function isFrameElement(value) {
    return (
      value !== null &&
      typeof value === "object" &&
      value.nodeType === 1 &&
      typeof value.getAttribute === "function"
    );
  }

  function highlightedElements(frame) {
    if (!(frame instanceof HTMLIFrameElement)) {
      return [];
    }
    try {
      return Array.from(
        frame.contentDocument?.querySelectorAll(
          "[data-adr-diff-status][data-adr-diff-target]",
        ) || [],
      );
    } catch {
      return [];
    }
  }

  function targetIndexForElement(element) {
    if (!isFrameElement(element)) {
      return null;
    }
    const targetIndex = Number.parseInt(element.dataset.adrDiffTarget || "", 10);
    return targetsByIndex.has(targetIndex) ? targetIndex : null;
  }

  function targetElements(targetIndex) {
    const matches = [];
    for (const [frame, elements] of frameElements.entries()) {
      for (const element of elements) {
        if (targetIndexForElement(element) === targetIndex) {
          matches.push({ element, frame });
        }
      }
    }
    return matches;
  }

  /**
   * 子リストを含めず、差分要素自身が所有する表示矩形を返す。
   * @param {Element} element 元画面の実在差分要素。
   * @returns {object} 画面内の上下左右と大きさ。
   */
  function originalRegionBounds(element) {
    const rect = element.getBoundingClientRect();
    let bottom = rect.bottom;
    // 親liの本文差分へ、独立した子項目の本文を巻き込まない。
    if (element.tagName === "LI") {
      for (const child of element.querySelectorAll("ul, ol")) {
        if (child.closest("li") === element) {
          bottom = Math.min(bottom, child.getBoundingClientRect().top);
        }
      }
    }
    return {
      left: rect.left,
      right: rect.right,
      top: rect.top,
      bottom,
      width: rect.width,
      height: Math.max(0, bottom - rect.top),
    };
  }

  /**
   * 変更なし本文・非テキスト・構造境界を挟まず隣接するか確認する。
   * @param {Element} previous 範囲内の末尾要素。
   * @param {Element} current 次の差分要素。
   * @returns {boolean} 同じ範囲へまとめられる場合はtrue。
   */
  function originalRegionIsAdjacent(previous, current) {
    if (
      previous.contains(current) || current.contains(previous) ||
      previous.closest("table, ul, ol, dl") !== current.closest("table, ul, ol, dl")
    ) {
      return false;
    }
    const range = current.ownerDocument.createRange();
    range.setStartAfter(previous);
    range.setEndBefore(current);
    const between = range.cloneContents();
    return (
      !between.textContent.trim() &&
      !between.querySelector("img, svg, hr, input, video, audio, iframe, object, embed, table, ul, ol")
    );
  }

  /**
   * 状態と表示番号を持つ、非操作の範囲レイヤーを初期化する。
   * @param {HTMLIFrameElement} frame 元画面のiframe。
   */
  function buildOriginalRegions(frame) {
    const doc = frame.contentDocument;
    if (!doc?.body) {
      return;
    }
    const previousState = frameRegions.get(frame);
    if (previousState?.layer.ownerDocument === doc) return;
    // 初期about:blankや元リンク遷移の後には新文書のレイヤーへ置き換える。
    previousState?.observer.disconnect();
    const layer = doc.createElement("div");
    layer.className = "adr-original-region-layer";
    layer.setAttribute("aria-hidden", "true");
    doc.body.append(layer);
    const observer = new ResizeObserver(() => schedule());
    const state = { layer, observer, pending: false };
    frameRegions.set(frame, state);
    const schedule = () => {
      if (state.pending) return;
      state.pending = true;
      window.requestAnimationFrame(() => {
        state.pending = false;
        updateOriginalRegions(frame);
      });
    };
    // ZIPにも抽出される同じ関数内で、位置変化の通知を集約する。
    doc.addEventListener("scroll", schedule, true);
    doc.addEventListener("load", schedule, true);
    frame.contentWindow.addEventListener("resize", schedule);
    observer.observe(doc.body);
    observer.observe(doc.documentElement);
    doc.fonts?.ready.then(schedule);
    updateOriginalRegions(frame);
  }

  /**
   * 上端ラベルを置ける本文外の余白があるか確認する。
   * @param {Element} first 範囲の先頭要素。
   * @param {object} bounds 範囲の表示矩形。
   * @returns {boolean} 直前の本文を覆わずラベルを置けるか。
   */
  function originalRegionLabelFits(first, bounds) {
    if (bounds.top < 18 || bounds.right - bounds.left < 170) return false;
    const doc = first.ownerDocument;
    const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    walker.currentNode = first;
    let node = walker.previousNode();
    while (node) {
      if (isFrameElement(node) && !node.contains(first) &&
          node.matches("img, svg, hr, input, video, audio, iframe, object, embed")) {
        const rect = node.getBoundingClientRect();
        if (rect.height > 0) return rect.bottom <= bounds.top - 18;
      } else if (node.nodeType === Node.TEXT_NODE && node.textContent.trim() &&
          !node.parentElement?.closest(".adr-original-diff-description, .adr-original-region-layer, script, style")) {
        const range = doc.createRange();
        range.selectNodeContents(node);
        const rect = range.getBoundingClientRect();
        if (rect.height > 0) return rect.bottom <= bounds.top - 18;
      }
      node = walker.previousNode();
    }
    return true;
  }

  /**
   * 現在の矩形へ帯と背景を配置し、表示範囲ごとに選択を示す。
   * @param {HTMLIFrameElement} frame 再配置する元画面のiframe。
   */
  function updateOriginalRegions(frame) {
    const state = frameRegions.get(frame);
    if (!state || !frame.contentDocument || !state.layer.isConnected) return;
    state.layer.hidden = !highlightsVisible;
    if (!highlightsVisible) return;
    const groups = [];
    for (const element of frameElements.get(frame) || []) {
      if (element.dataset.adrDiffGap === "true") continue;
      const rect = originalRegionBounds(element);
      if (rect.width <= 0 || rect.height <= 0) continue;
      const index = targetIndexForElement(element);
      const status = element.dataset.adrDiffStatus;
      const last = groups[groups.length - 1];
      if (
        last && last.index === index && last.status === status &&
        rect.top >= last.bottom - 1 &&
        Math.min(last.right, rect.right) > Math.max(last.left, rect.left) &&
        originalRegionIsAdjacent(last.elements[last.elements.length - 1], element)
      ) {
        last.elements.push(element);
        last.left = Math.min(last.left, rect.left);
        last.right = Math.max(last.right, rect.right);
        last.bottom = rect.bottom;
      } else {
        groups.push({ ...rect, index, status, elements: [element] });
      }
    }
    // 表示レイヤーだけを更新し、本文・フォーカス・元の属性は維持する。
    while (state.layer.children.length > groups.length) state.layer.lastChild.remove();
    groups.forEach((group, ordinal) => {
      let region = state.layer.children[ordinal];
      if (!region) {
        region = frame.contentDocument.createElement("div");
        region.className = "adr-original-region";
        const label = frame.contentDocument.createElement("span");
        label.className = "adr-original-region-label";
        const selected = frame.contentDocument.createElement("span");
        selected.className = "adr-original-region-selected-label";
        selected.textContent = _("選択中");
        region.append(label, selected);
        state.layer.append(region);
      }
      region.dataset.adrRegionStatus = group.status;
      region.dataset.adrRegionTarget = String(group.index);
      region.dataset.adrRegionCount = String(group.elements.length);
      region.dataset.adrRegionSelected = String(group.index === selectedTargetIndex);
      region.style.left = `${group.left - 6}px`;
      region.style.top = `${group.top}px`;
      region.style.width = `${group.right - group.left + 6}px`;
      region.style.height = `${group.bottom - group.top}px`;
      region.children[0].textContent = _("差分 %(position)s・%(status)s", { position: group.index, status: statusLabels[group.status] || _("変更") });
      const fits = originalRegionLabelFits(group.elements[0], group);
      region.children[0].hidden = !fits;
      region.children[1].hidden = !fits || group.index !== selectedTargetIndex;
    });
  }

  /**
   * 対象要素の先頭がiframe内の上端余白へ来るよう、元画面文書だけを移動する。
   *
   * @param {Element} element 移動先となる元画面内の要素。
   * @param {boolean} reducedMotion 動きを抑制する利用者設定が有効か。
   */
  function scrollFrameElementIntoView(element, reducedMotion) {
    if (!isFrameElement(element)) {
      return;
    }
    const frameWindow = element.ownerDocument.defaultView;
    if (frameWindow === null) {
      return;
    }
    const bounds = element.getBoundingClientRect();
    const computedMargin = Number.parseFloat(
      frameWindow.getComputedStyle(element).scrollMarginTop,
    );
    // 中央配置をやめ、注釈CSSのscroll-marginを残してブロック先頭を表示する。
    const topMargin = Number.isFinite(computedMargin)
      ? Math.max(0, computedMargin)
      : 0;
    frameWindow.scrollTo({
      behavior: reducedMotion ? "auto" : "smooth",
      left: frameWindow.scrollX,
      top: Math.max(0, frameWindow.scrollY + bounds.top - topMargin),
    });
  }

  function preferredTargetElement(targetIndex) {
    const matches = targetElements(targetIndex);
    // 位置ガイドも両iframeの移動対象にするが、フォーカスと理由は実在本文を優先する。
    return (
      matches.find(
        ({ element, frame }) =>
          frame.dataset.originalDiffFrame === "new" &&
          element.dataset.adrDiffGap !== "true",
      ) ||
      matches.find(({ element }) => element.dataset.adrDiffGap !== "true") ||
      matches.find(({ frame }) => frame.dataset.originalDiffFrame === "new") ||
      matches[0] ||
      null
    );
  }

  function syncSelectedElement(element, selected) {
    if (!isFrameElement(element)) {
      return;
    }
    if (!element.hasAttribute("data-adr-original-current-bound")) {
      const hadOriginalCurrent = element.hasAttribute("aria-current");
      element.dataset.adrOriginalCurrentBound = "true";
      element.dataset.adrOriginalHadAriaCurrent = hadOriginalCurrent ? "true" : "false";
      element.dataset.adrOriginalAriaCurrent = element.getAttribute("aria-current") || "";
    }
    if (selected && highlightsVisible) {
      element.dataset.adrDiffSelected = "true";
      element.setAttribute("aria-current", "location");
      return;
    }
    delete element.dataset.adrDiffSelected;
    if (element.dataset.adrOriginalHadAriaCurrent === "true") {
      element.setAttribute("aria-current", element.dataset.adrOriginalAriaCurrent || "");
    } else {
      element.removeAttribute("aria-current");
    }
  }

  function syncSelectedElements() {
    for (const elements of frameElements.values()) {
      for (const element of elements) {
        syncSelectedElement(
          element,
          selectedTargetIndex !== null &&
            targetIndexForElement(element) === selectedTargetIndex,
        );
      }
    }
    for (const frame of frameRegions.keys()) updateOriginalRegions(frame);
  }

  function syncHighlightedElement(element) {
    if (!isFrameElement(element)) {
      return;
    }
    const descriptionId = element.dataset.adrDiffDescriptionId || "";
    const originalTabindex = element.dataset.adrOriginalTabindex || "";
    const originalDescribedby = element.dataset.adrOriginalDescribedby || "";
    if (highlightsVisible) {
      element.setAttribute("tabindex", originalTabindex || "0");
      element.setAttribute(
        "aria-describedby",
        [originalDescribedby, descriptionId].filter(Boolean).join(" "),
      );
    } else {
      if (originalTabindex) {
        element.setAttribute("tabindex", originalTabindex);
      } else {
        element.removeAttribute("tabindex");
      }
      if (originalDescribedby) {
        element.setAttribute("aria-describedby", originalDescribedby);
      } else {
        element.removeAttribute("aria-describedby");
      }
    }
    const description = descriptionId
      ? element.ownerDocument.getElementById(descriptionId)
      : null;
    if (isFrameElement(description)) {
      description.setAttribute("aria-hidden", highlightsVisible ? "false" : "true");
    }
  }

  function syncFineGrainedLabels(frame) {
    if (!(frame instanceof HTMLIFrameElement)) {
      return;
    }
    const elements = Array.from(
      frame.contentDocument?.querySelectorAll(
        "[data-adr-original-highlight-label]",
      ) || [],
    );
    for (const element of elements) {
      if (!isFrameElement(element)) {
        continue;
      }
      const label = element.dataset.adrOriginalHighlightLabel || "";
      const hasOriginalLabel = element.hasAttribute(
        "data-adr-original-aria-label",
      );
      const originalLabel = element.dataset.adrOriginalAriaLabel || "";
      if (highlightsVisible && label) {
        element.setAttribute("aria-label", label);
      } else if (hasOriginalLabel && originalLabel) {
        element.setAttribute("aria-label", originalLabel);
      } else {
        element.removeAttribute("aria-label");
      }
    }
  }

  function syncFrame(frame) {
    if (!(frame instanceof HTMLIFrameElement)) {
      return;
    }
    try {
      const root = frame.contentDocument?.documentElement;
      if (isFrameElement(root)) {
        root.dataset.adrDiffHighlights = highlightsVisible ? "on" : "off";
      }
      const elements = highlightedElements(frame);
      frameElements.set(frame, elements);
      for (const element of elements) {
        syncHighlightedElement(element);
      }
      syncFineGrainedLabels(frame);
      buildOriginalRegions(frame);
      syncSelectedElements();
      setOriginalFrameInset(frame, originalFrameInset);
    } catch {
      // 同一originでない表示へ遷移したiframeは操作せず、ヘッダー導線を残す。
    }
  }

  function parsedReasons(element) {
    if (!isFrameElement(element)) {
      return [];
    }
    try {
      const values = JSON.parse(element.dataset.adrDiffReasons || "[]");
      if (!Array.isArray(values)) {
        return [];
      }
      return values.filter(
        (value) =>
          value !== null &&
          typeof value === "object" &&
          typeof value.label === "string" &&
          typeof value.technical === "boolean",
      );
    } catch {
      return [];
    }
  }

  function appendReasonItem(list, reason) {
    if (!(list instanceof HTMLElement)) {
      return;
    }
    const item = document.createElement("li");
    const label = document.createElement("strong");
    label.textContent = reason.label;
    item.append(label);
    if (typeof reason.old === "string" || typeof reason.new === "string") {
      const values = document.createElement("div");
      values.className = "original-reason-values";
      const oldValue = document.createElement("span");
      oldValue.textContent = _("変更前: %(value)s", { value: typeof reason.old === "string" ? reason.old : _("（なし）") });
      const newValue = document.createElement("span");
      newValue.textContent = _("変更後: %(value)s", { value: typeof reason.new === "string" ? reason.new : _("（なし）") });
      values.append(oldValue, newValue);
      item.append(values);
    }
    list.append(item);
  }

  function showReasonEmpty(message) {
    if (reasonEmpty instanceof HTMLElement) {
      reasonEmpty.textContent = message;
      reasonEmpty.hidden = false;
    }
    if (reasonContent instanceof HTMLElement) {
      reasonContent.hidden = true;
    }
    if (reasonStatus instanceof HTMLElement) {
      reasonStatus.hidden = true;
      reasonStatus.className = "status";
    }
    if (reasonPanel instanceof HTMLElement) {
      delete reasonPanel.dataset.originalReasonActive;
    }
  }

  function updateDetailLink(targetIndex) {
    // レビュー領域OFFでも、ヘッダーから同じ選択位置へ往復する。
    for (const link of reasonDetailLinks) {
      if (link instanceof HTMLAnchorElement) {
        link.href =
          pageDetailUrl && Number.isInteger(targetIndex) && targetIndex > 0
            ? `${pageDetailUrl}#diff-target-${targetIndex}`
            : pageDetailUrl;
      }
    }
  }

  function withOriginalViewState(value) {
    if (!value) {
      return value;
    }
    const url = new URL(value, window.location.href);
    if (reviewInfoVisible) {
      url.searchParams.set("review_info", "visible");
    } else {
      url.searchParams.delete("review_info");
    }
    if (offline) {
      if (focusMode) url.searchParams.set("original_mode", "focus");
      else url.searchParams.delete("original_mode");
    } else if (url.searchParams.has("original_mode")) {
      url.searchParams.set("original_mode", focusMode ? "focus" : "standard");
    }
    return `${url.pathname}${url.search}${url.hash}`;
  }

  function updateReviewInfoVisibility() {
    if (reviewInfoToggle instanceof HTMLButtonElement) {
      reviewInfoToggle.setAttribute(
        "aria-pressed",
        reviewInfoVisible ? "true" : "false",
      );
    }
    if (reviewInfoState instanceof HTMLElement) {
      reviewInfoState.textContent = reviewInfoVisible ? "ON" : "OFF";
    }
    if (reviewInfoPanel instanceof HTMLElement) {
      reviewInfoPanel.hidden = !reviewInfoVisible;
    }
    if (reviewInfoInput instanceof HTMLInputElement) {
      reviewInfoInput.value = reviewInfoVisible ? "visible" : "hidden";
    }

    pageDetailUrl = withOriginalViewState(pageDetailUrl);
    for (const link of reviewInfoLinks) {
      if (link instanceof HTMLAnchorElement) {
        link.href = withOriginalViewState(link.href);
      }
    }
    updateDetailLink(selectedTargetIndex);
    window.history.replaceState({}, "", withOriginalViewState(window.location.href));
    updateOriginalToolbarInset();
  }

  /**
   * 操作バーに重なる高さを元文書の末尾に確保する。
   * @param {HTMLIFrameElement} frame 注釈付き元画面のiframe。
   * @param {number} inset スクロールして表示できるようにする末尾の高さ。
   */
  function setOriginalFrameInset(frame, inset) {
    const doc = frame.contentDocument;
    if (!doc?.body) return;
    let spacer = frameScrollSpacers.get(doc);
    if (inset === 0) {
      spacer?.remove();
      doc.documentElement.removeAttribute("data-adr-original-focus-space");
      doc.documentElement.style.removeProperty("--adr-original-toolbar-inset");
      return;
    }
    if (!spacer) {
      spacer = doc.createElement("div");
      spacer.className = "adr-original-scroll-end";
      spacer.setAttribute("aria-hidden", "true");
      frameScrollSpacers.set(doc, spacer);
    }
    if (!spacer.isConnected) doc.body.append(spacer);
    doc.documentElement.setAttribute("data-adr-original-focus-space", "");
    doc.documentElement.style.setProperty("--adr-original-toolbar-inset", `${inset}px`);
  }

  /** フローティングバーの配置から、本文またはレビュー欄の末尾余白を更新する。 */
  function updateOriginalToolbarInset() {
    const inset = focusMode && toolbar
      ? Math.max(0, Math.ceil(window.innerHeight - toolbar.getBoundingClientRect().top + 6))
      : 0;
    originalCompare.style.setProperty("--original-toolbar-inset", `${inset}px`);
    // レビュー欄が開いている場合は欄の下にバーの余白を確保する。
    originalFrameInset = reviewInfoVisible ? 0 : inset;
    for (const frame of frames) setOriginalFrameInset(frame, originalFrameInset);
  }

  /** 現在のモードを同じ操作行へ反映する。 */
  function renderOriginalMode() {
    originalCompare.dataset.originalMode = focusMode ? "focus" : "standard";
    topbar.hidden = focusMode;
    focusActions.hidden = !focusMode;
    toolbar.setAttribute("aria-label", focusMode ? _("集中モードの操作") : _("元画面のレビュー操作"));
    updateReviewInfoVisibility();
  }

  /**
   * 比較状態とスクロール座標を保持し、表示モードだけを切り替える。
   * @param {boolean} moveFocus モード切替ボタンから操作した場合はtrue。
   */
  function toggleOriginalMode(moveFocus) {
    const positions = frames.flatMap((frame) => {
      const view = frame.contentDocument?.defaultView;
      return view ? [{ view, left: view.scrollX, top: view.scrollY }] : [];
    });
    const left = viewport.scrollLeft;
    const top = viewport.scrollTop;
    const active = document.activeElement;
    const hidesActive = focusMode ? focusActions.contains(active) : topbar.contains(active);
    focusMode = !focusMode;
    renderOriginalMode();
    viewport.scrollTo({ left, top, behavior: "instant" });
    for (const { view, left, top } of positions) view.scrollTo({ left, top, behavior: "instant" });
    if (moveFocus || hidesActive) {
      (focusMode ? exitFocus : enterFocus).focus({ preventScroll: true });
    }
    if (!offline) {
      originalCompare.dispatchEvent(new CustomEvent("original-compare-mode-change", {
        detail: originalCompare.dataset.originalMode,
        bubbles: true,
      }));
    }
  }

  function showReasonFallback(target) {
    if (target === undefined || target === null) {
      showReasonEmpty(_("表示対象の差分はない。"));
      return;
    }
    if (!highlightsVisible) {
      showReasonEmpty(_("差分ハイライトがOFFのため、変更理由も非表示である。"));
      return;
    }
    const statusLabel = statusLabels[target.status] || _("変更");
    if (reasonEmpty instanceof HTMLElement) {
      reasonEmpty.hidden = true;
    }
    if (reasonContent instanceof HTMLElement) {
      reasonContent.hidden = false;
    }
    if (reasonCurrent instanceof HTMLElement) {
      reasonCurrent.textContent = _("%(statusLabel)s差分を選択中", { statusLabel });
    }
    if (reasonStatus instanceof HTMLElement) {
      reasonStatus.hidden = false;
      reasonStatus.className = `status status-${target.status}`;
      reasonStatus.textContent = statusLabel;
    }
    if (reasonList instanceof HTMLElement) {
      reasonList.replaceChildren();
      appendReasonItem(reasonList, {
        label: _("元画面を読み込み中、または対象DOMへ対応できないため差分詳細を利用する"),
      });
    }
    if (reasonTechnicalList instanceof HTMLElement) {
      reasonTechnicalList.replaceChildren();
    }
    if (reasonTechnical instanceof HTMLDetailsElement) {
      reasonTechnical.hidden = true;
      reasonTechnical.open = false;
    }
    updateDetailLink(target.index);
    if (reasonPanel instanceof HTMLElement) {
      reasonPanel.dataset.originalReasonActive = "true";
    }
  }

  function updateOriginalComments(target) {
    if (commentList instanceof HTMLElement) {
      if (target?.template instanceof HTMLTemplateElement) {
        commentList.replaceChildren(target.template.content.cloneNode(true));
      } else {
        const empty = document.createElement("p");
        empty.className = "original-comment-empty";
        empty.textContent = emptySelectionMessage;
        commentList.replaceChildren(empty);
      }
    }
    if (commentCount instanceof HTMLElement) {
      commentCount.textContent = String(target?.commentCount || 0);
    }
    if (commentDiffId instanceof HTMLInputElement) {
      commentDiffId.value = target?.blockId || "";
    }
    if (commentReturnFragment instanceof HTMLInputElement) {
      commentReturnFragment.value = target ? `diff-target-${target.index}` : "";
    }
    if (commentForm instanceof HTMLFormElement) {
      const disabled = target === undefined || target === null;
      const textarea = commentForm.querySelector("textarea");
      const submit = commentForm.querySelector('button[type="submit"]');
      if (textarea instanceof HTMLTextAreaElement) {
        textarea.disabled = disabled;
      }
      if (submit instanceof HTMLButtonElement) {
        submit.disabled = disabled;
      }
    }
    if (document.body.hasAttribute("data-review-editable")) {
      originalCompare.dataset.reviewResponseDiff = target?.blockId || "";
      originalCompare.dispatchEvent(new Event("review-response-selection"));
    }
  }

  /**
   * 選択差分の位置情報を理由パネルと詳細ダイアログへ同期する。
   * @param {object|null} target 選択差分とサーバー生成済み位置テンプレート。
   */
  function updateOriginalLocation(target) {
    // サーバー生成済みの同じ位置情報を再利用し、全文を切り捨てない。
    for (const host of [locationHost, locationDetailHost]) {
      if (!(host instanceof HTMLElement)) {
        continue;
      }
      if (target?.locationTemplate instanceof HTMLTemplateElement) {
        const content = target.locationTemplate.content.cloneNode(true);
        if (host === locationDetailHost) {
          // ダイアログの差分IDは固定要素を選択更新処理で同期する。
          content.querySelector(".diff-location-technical")?.remove();
        }
        host.replaceChildren(content);
      } else {
        host.replaceChildren();
      }
    }
  }

  function updateOriginalNavigation(target) {
    const total = targets.length;
    const position = target?.index || 0;
    if (navigationFirst instanceof HTMLButtonElement) {
      // 先頭選択中でも手動スクロール後に同じ差分へ戻れるようにする。
      navigationFirst.disabled = total === 0;
    }
    if (navigationPrevious instanceof HTMLButtonElement) {
      navigationPrevious.disabled = position <= 1;
    }
    if (navigationNext instanceof HTMLButtonElement) {
      navigationNext.disabled = total === 0 || position >= total;
    }
    if (navigationPosition instanceof HTMLOutputElement) {
      navigationPosition.textContent = total > 0 && position === 0
        ? _("未選択 / %(total)s", { total })
        : `${position} / ${total}`;
    }
    if (navigationId instanceof HTMLElement) {
      navigationId.textContent = target?.blockId || _("なし");
    }
    if (navigationLocation instanceof HTMLElement) {
      navigationLocation.textContent =
        target?.locationTemplate?.dataset.originalLocationLabel || _("なし");
      navigationLocation.title = navigationLocation.textContent;
    }
    for (const opener of locationOpeners) {
      opener.disabled = !target;
      opener.setAttribute(
        "aria-label",
        _("選択位置の詳細: %(context)s", { context: target?.locationTemplate?.dataset.originalLocationLabel || _("なし") }),
      );
    }
    if (navigationLive instanceof HTMLElement) {
      const statusLabel = target ? statusLabels[target.status] || _("変更") : "";
      navigationLive.textContent = target
        ? _("差分 %(position)s / %(total)s、%(statusLabel)s、%(context)sを選択中", { position, total, statusLabel, context: target.locationTemplate?.dataset.originalLocationLabel || _("位置情報なし") })
        : emptySelectionMessage;
    }
  }

  function updateOriginalFragment(targetIndex) {
    const nextUrl = new URL(window.location.href);
    nextUrl.hash = `diff-target-${targetIndex}`;
    window.history.replaceState(null, "", nextUrl);
  }

  function selectOriginalTarget(
    targetIndex,
    { element = null, frame = null, focus = false, focusElement = true, updateFragment = true } = {},
  ) {
    const target = targetsByIndex.get(targetIndex);
    if (target === undefined) {
      return;
    }
    const changedTarget = selectedTargetIndex !== targetIndex;
    selectedTargetIndex = targetIndex;
    syncSelectedElements();
    updateOriginalNavigation(target);
    // 同じ差分のiframe読込・再移動で、編集中のコメント欄を作り直さない。
    if (changedTarget) {
      updateOriginalComments(target);
      updateOriginalLocation(target);
    }

    const selectedPair =
      isFrameElement(element) && frame instanceof HTMLIFrameElement
        ? { element, frame }
        : preferredTargetElement(targetIndex);
    if (selectedPair !== null && highlightsVisible) {
      showReasonsForElement(selectedPair.element, selectedPair.frame);
    } else {
      showReasonFallback(target);
    }
    if (updateFragment) {
      updateOriginalFragment(targetIndex);
    }
    if (focus && highlightsVisible) {
      const reducedMotion = window.matchMedia(
        "(prefers-reduced-motion: reduce)",
      ).matches;
      const scrolledFrames = new Set();
      // 各iframeの代表要素を1件ずつ移動し、変更前後の表示位置を同期する。
      for (const match of targetElements(targetIndex)) {
        if (scrolledFrames.has(match.frame)) {
          continue;
        }
        scrolledFrames.add(match.frame);
        scrollFrameElementIntoView(match.element, reducedMotion);
      }
      if (focusElement && selectedPair !== null) {
        // フォーカスは1要素だけへ移し、両iframeのスクロール位置を維持する。
        selectedPair.element.focus({ preventScroll: true });
      }
    }
  }

  function selectOriginalElement(
    element,
    frame,
    { focus = false, updateFragment = true } = {},
  ) {
    const targetIndex = targetIndexForElement(element);
    if (targetIndex === null) {
      return false;
    }
    selectOriginalTarget(targetIndex, { element, frame, focus, updateFragment });
    return true;
  }

  function showReasonsForElement(element, frame) {
    if (!highlightsVisible || !isFrameElement(element)) {
      return;
    }
    const reasons = parsedReasons(element);
    const normalReasons = reasons.filter((reason) => !reason.technical);
    const technicalReasons = reasons.filter((reason) => reason.technical);
    const status = element.dataset.adrDiffStatus || "changed";
    const side =
      frame instanceof HTMLIFrameElement && frame.dataset.originalDiffFrame === "old"
        ? _("変更前")
        : _("変更後");
    if (reasonEmpty instanceof HTMLElement) {
      reasonEmpty.hidden = true;
    }
    if (reasonContent instanceof HTMLElement) {
      reasonContent.hidden = false;
    }
    if (reasonCurrent instanceof HTMLElement) {
      const targetKind = element.dataset.adrDiffGap === "true" ? _("位置") : _("差分");
      reasonCurrent.textContent = _("%(side)sの%(status)s%(targetKind)s", { side, status: statusLabels[status] || _("変更"), targetKind });
    }
    if (reasonStatus instanceof HTMLElement) {
      reasonStatus.hidden = false;
      reasonStatus.className = `status status-${status}`;
      reasonStatus.textContent = statusLabels[status] || _("変更");
    }
    if (reasonList instanceof HTMLElement) {
      reasonList.replaceChildren();
      const visibleReasons = normalReasons.length
        ? normalReasons
        : [{ label: _("%(status)sされた本文ブロック", { status: statusLabels[status] || _("変更") }) }];
      for (const reason of visibleReasons) {
        appendReasonItem(reasonList, reason);
      }
    }
    if (reasonTechnicalList instanceof HTMLElement) {
      reasonTechnicalList.replaceChildren();
      for (const reason of technicalReasons) {
        appendReasonItem(reasonTechnicalList, reason);
      }
    }
    if (reasonTechnical instanceof HTMLDetailsElement) {
      reasonTechnical.hidden = technicalReasons.length === 0;
      reasonTechnical.open = false;
    }
    const targetIndex = Number.parseInt(element.dataset.adrDiffTarget || "", 10);
    updateDetailLink(targetIndex);
    if (reasonPanel instanceof HTMLElement) {
      reasonPanel.dataset.originalReasonActive = "true";
    }
  }

  function bindFrame(frame) {
    if (!(frame instanceof HTMLIFrameElement)) {
      return;
    }
    const frameDocument = frame.contentDocument;
    if (frameDocument === null || frameDocument.documentElement.dataset.adrParentBound) {
      syncFrame(frame);
      return;
    }
    frameDocument.documentElement.dataset.adrParentBound = "true";
    // レイアウトの移動だけで発生するポインター境界イベントでは選択を上書きしない。
    let hoveredTarget = null;
    frameDocument.documentElement.addEventListener("pointerleave", () => {
      hoveredTarget = null;
    });
    frameDocument.addEventListener(
      "pointermove",
      (event) => {
        const target = event.target;
        const element = isFrameElement(target)
          ? target.closest("[data-adr-diff-status][data-adr-diff-target]")
          : null;
        if (highlightsVisible && element !== hoveredTarget) {
          selectOriginalElement(element, frame, { updateFragment: false });
        }
        hoveredTarget = element;
      },
      true,
    );
    frameDocument.addEventListener(
      "focusin",
      (event) => {
        if (!highlightsVisible) {
          return;
        }
        const target = event.target;
        const element = isFrameElement(target)
          ? target.closest("[data-adr-diff-status][data-adr-diff-target]")
          : null;
        selectOriginalElement(element, frame);
      },
      true,
    );
    frameDocument.addEventListener(
      "click",
      (event) => {
        if (!highlightsVisible) {
          return;
        }
        const target = event.target;
        const element =
          isFrameElement(target)
            ? target.closest("[data-adr-diff-status][data-adr-diff-target]")
            : null;
        if (selectOriginalElement(element, frame)) {
          event.preventDefault();
          event.stopPropagation();
        }
      },
      true,
    );
    frameDocument.addEventListener(
      "keydown",
      (event) => {
        if (
          !highlightsVisible ||
          (event.key !== "Enter" && event.key !== " ")
        ) {
          return;
        }
        const target = event.target;
        const element =
          isFrameElement(target)
            ? target.closest("[data-adr-diff-status][data-adr-diff-target]")
            : null;
        if (selectOriginalElement(element, frame)) {
          event.preventDefault();
          event.stopPropagation();
        }
      },
      true,
    );
    frameDocument.addEventListener("keydown", handleOriginalKeys);
    syncFrame(frame);
    if (selectedTargetIndex !== null) {
      selectOriginalTarget(selectedTargetIndex, { updateFragment: false });
    }
  }

  function updateOriginalHighlights() {
    if (toggle instanceof HTMLButtonElement) {
      toggle.setAttribute("aria-pressed", highlightsVisible ? "true" : "false");
    }
    if (stateLabel instanceof HTMLElement) {
      stateLabel.textContent = highlightsVisible ? "ON" : "OFF";
    }
    for (const frame of frames) {
      syncFrame(frame);
    }
    if (!highlightsVisible) {
      showReasonEmpty(_("差分ハイライトがOFFのため、変更理由も非表示である。"));
      return;
    }
    if (selectedTargetIndex === null) {
      showReasonEmpty(emptySelectionMessage);
      return;
    }
    const selectedPair = preferredTargetElement(selectedTargetIndex);
    if (selectedPair !== null) {
      showReasonsForElement(selectedPair.element, selectedPair.frame);
    } else {
      showReasonFallback(targetsByIndex.get(selectedTargetIndex));
    }
  }

  originalCompare.setAttribute("data-original-enhanced", "");
  enterFocus.hidden = false;
  renderOriginalMode();
  const toolbarObserver = new ResizeObserver(updateOriginalToolbarInset);
  toolbarObserver.observe(toolbar);
  window.addEventListener("resize", updateOriginalToolbarInset);
  enterFocus.addEventListener("click", () => toggleOriginalMode(true));
  exitFocus.addEventListener("click", () => toggleOriginalMode(true));
  document.addEventListener("keydown", handleOriginalKeys);

  for (const frame of frames) {
    if (!(frame instanceof HTMLIFrameElement)) {
      continue;
    }
    frame.addEventListener("load", () => bindFrame(frame));
    if (frame.contentDocument?.readyState === "complete") {
      bindFrame(frame);
    }
  }
  if (toggle instanceof HTMLButtonElement) {
    toggle.addEventListener("click", () => {
      highlightsVisible = !highlightsVisible;
      updateOriginalHighlights();
    });
  }
  if (reviewInfoToggle instanceof HTMLButtonElement) {
    reviewInfoToggle.addEventListener("click", () => {
      reviewInfoVisible = !reviewInfoVisible;
      updateReviewInfoVisibility();
    });
  }
  // ネイティブのモーダルでTab/Escapeを扱い、閉じた後も操作位置を保つ。
  if (
    locationDialog instanceof HTMLDialogElement &&
    locationClose instanceof HTMLButtonElement
  ) {
    for (const opener of locationOpeners) {
      opener.addEventListener("click", () => {
        locationTrigger = opener;
        locationDialog.showModal();
      });
    }
    locationClose.addEventListener("click", () => locationDialog.close());
    locationDialog.addEventListener("close", () => {
      locationTrigger?.focus({ preventScroll: true });
    });
  }
  for (const opener of menuButtons) {
    opener.addEventListener("click", () => {
      menuTrigger = opener;
      moreMenu.showModal();
    });
  }
  menuClose.addEventListener("click", () => moreMenu.close());
  moreMenu.addEventListener("close", () => menuTrigger?.focus({ preventScroll: true }));

  /**
   * 親画面と元文書で同じショートカットを扱う。モーダルのEscapeはブラウザーへ委ねる。
   * @param {KeyboardEvent} event 親画面または同一originのiframeでのキー入力。
   */
  function handleOriginalKeys(event) {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229 ||
        event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
        moreMenu.open || locationDialog.open ||
        document.querySelector("dialog[data-file-switch-modal][open]")) return;
    const target = event.target;
    if ((isFrameElement(target) && (target.isContentEditable ||
        target.closest('input, textarea, select, [role="textbox"]'))) ||
        (reviewInfoVisible && commentList?.querySelector("[data-comment-edit-form]:not([hidden])"))) return;
    if (event.key.toLowerCase() === "f" || (event.key === "Escape" && focusMode)) {
      event.preventDefault();
      if (!event.repeat) toggleOriginalMode(false);
    } else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      // 親画面からの連続キー操作を維持し、iframe起点では選択差分へフォーカスする。
      const fromFrame = isFrameElement(target) && target.ownerDocument !== document;
      moveOriginalTarget(event.key === "ArrowLeft" ? -1 : 1, fromFrame);
    }
  }

  function moveOriginalTarget(offset, focusElement) {
    const currentPosition = targets.findIndex(
      (target) => target.index === selectedTargetIndex,
    );
    // 未選択状態の次操作は文書順の先頭へ進む。
    const nextTarget = targets[currentPosition + offset];
    if (nextTarget !== undefined) {
      selectOriginalTarget(nextTarget.index, { focus: true, focusElement });
    }
  }

  /**
   * 集中モードでは操作行にフォーカスを保ち、標準のポインター操作は元文書へ移す。
   * @param {MouseEvent} event 差分移動ボタンのクリック。
   * @returns {boolean} 元文書の選択箇所へフォーカスを移す場合はtrue。
   */
  function focusOriginalTargetFromButton(event) {
    if (focusMode) event.currentTarget.focus({ preventScroll: true });
    return !focusMode && event.detail > 0;
  }

  if (navigationFirst instanceof HTMLButtonElement) {
    navigationFirst.addEventListener("click", (event) => {
      if (targets[0] !== undefined) {
        selectOriginalTarget(targets[0].index, { focus: true, focusElement: focusOriginalTargetFromButton(event) });
      }
    });
  }
  if (navigationPrevious instanceof HTMLButtonElement) {
    navigationPrevious.addEventListener("click", (event) => moveOriginalTarget(-1, focusOriginalTargetFromButton(event)));
  }
  if (navigationNext instanceof HTMLButtonElement) {
    navigationNext.addEventListener("click", (event) => moveOriginalTarget(1, focusOriginalTargetFromButton(event)));
  }
  // 動的に複製したコメント操作フォームへ、送信時点の表示状態と選択差分を反映する。
  originalCompare.addEventListener("submit", (event) => {
    const form = event.target;
    if (
      !(form instanceof HTMLFormElement) ||
      !form.matches("[data-comment-context-form]")
    ) {
      return;
    }
    const reviewInfoContext = form.querySelector('input[name="review_info"]');
    if (reviewInfoContext instanceof HTMLInputElement) {
      reviewInfoContext.value = reviewInfoVisible ? "visible" : "hidden";
    }
    const returnFragment = form.querySelector("[data-diff-return-fragment]");
    if (
      returnFragment instanceof HTMLInputElement &&
      selectedTargetIndex !== null
    ) {
      returnFragment.value = `diff-target-${selectedTargetIndex}`;
    }
  });
  if (commentForm instanceof HTMLFormElement) {
    commentForm.addEventListener("submit", (event) => {
      if (selectedTargetIndex === null) {
        event.preventDefault();
        return;
      }
      if (commentReturnFragment instanceof HTMLInputElement) {
        commentReturnFragment.value = `diff-target-${selectedTargetIndex}`;
      }
    });
  }

  const initialFragment = window.location.hash.match(/^#diff-target-([1-9][0-9]*)$/);
  const fragmentIndex = initialFragment
    ? Number.parseInt(initialFragment[1], 10)
    : null;
  // 有効なfragmentを指定した表示だけ選択を復元し、通常の初期表示は未選択にする。
  const initialTarget = targetsByIndex.get(fragmentIndex);
  if (initialTarget !== undefined) {
    selectOriginalTarget(initialTarget.index, { updateFragment: false });
  } else {
    updateOriginalNavigation(null);
    updateOriginalComments(null);
    showReasonEmpty(emptySelectionMessage);
  }
  updateOriginalHighlights();
  updateReviewInfoVisibility();
}
