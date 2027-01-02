/** 閲覧専用レビュー用パッケージの差分ナビゲーションを初期化する。 */
const diffNavigation = document.querySelector("[data-diff-navigation]");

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
  const fragmentLinks = Array.from(
    document.querySelectorAll("[data-preserve-diff-fragment]"),
  ).filter((link) => link instanceof HTMLAnchorElement);
  // 差分選択に依存せず、明示した元画面比較の表示状態を引き継ぐ。
  const viewParams = new URLSearchParams(window.location.search);
  const visible = viewParams.get("review_info") === "visible";
  const focused = viewParams.get("original_mode") === "focus";
  if (visible || focused) {
    for (const link of fragmentLinks) {
      const url = new URL(link.href);
      if (visible) url.searchParams.set("review_info", "visible");
      if (focused) url.searchParams.set("original_mode", "focus");
      link.href = url.href;
    }
  }
  const statusLabels = {
    added: _("追加"),
    deleted: _("削除"),
    changed: _("変更"),
  };
  const seenDiffIds = new Set();
  const targets = [];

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
  }

  const markerButtons = [];
  let currentIndex = -1;

  function statusLabel(target) {
    return statusLabels[target.dataset.diffStatus] || _("変更");
  }

  function contextLabel(target) {
    return target.dataset.diffContext || _("位置情報なし");
  }

  // 固定HTMLに埋め込まれた件数だけを受け入れ、不正値は安全な0件表示へ戻す。
  function commentCount(target) {
    const value = Number.parseInt(target.dataset.diffCommentCount || "", 10);
    return Number.isInteger(value) && value >= 0 ? value : 0;
  }

  function updateFragmentLinks(anchor) {
    for (const link of fragmentLinks) {
      link.hash = anchor;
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
      window.history.replaceState(null, "", `#${target.id}`);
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

  // 編集可能パッケージでは既存の位置レールと読み上げ名を保存直後に同期する。
  document.addEventListener("review-response-counts-changed", () => {
    for (const [index, target] of targets.entries()) {
      const position = index + 1;
      const label = statusLabel(target);
      const count = commentCount(target);
      target.setAttribute("aria-label", _("%(position)s件目の%(status)s差分、%(context)s、コメント%(comments)s件", { position, status: label, context: contextLabel(target), comments: count }));
      const marker = markerButtons[index];
      if (marker) {
        marker.setAttribute("aria-label", _("%(position)s / %(total)s、%(label)s差分、%(context)s、コメント%(value5)s件へ移動", { position, total: targets.length, label, context: contextLabel(target), value5: count }));
        marker.querySelector(".diff-navigation-marker-text").textContent = `${position} ${label}（${count}）`;
      }
      if (index === currentIndex && liveRegion instanceof HTMLElement) {
        liveRegion.textContent = _("%(position)s / %(total)s、%(value3)s差分、%(context)s、コメント%(comments)s件を選択", { position, total: targets.length, value3: label, context: contextLabel(target), comments: count });
      }
    }
  });

  updateNavigationState();
  const initialFragment = window.location.hash.slice(1);
  const initialIndex = targets.findIndex((target) => target.id === initialFragment);
  if (initialIndex >= 0) {
    selectTarget(initialIndex, { updateFragment: false });
  }
}
