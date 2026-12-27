/** 差分詳細の情報・コメント操作を通常Web UIと閲覧専用ZIPで共通化する。 */
(() => {
  /** aria-controlsに対応する、同じ画面の操作対象を取得する。 */
  function controlledElement(button) {
    return document.getElementById(button.getAttribute("aria-controls") || "");
  }

  /** 新規コメントフォームの表示とフォーカスを更新する。 */
  function openComposer(button) {
    const form = controlledElement(button);
    if (!(form instanceof HTMLFormElement)) return;
    form.hidden = false;
    button.setAttribute("aria-expanded", "true");
    form.querySelector("textarea")?.focus();
  }

  /** コメント領域を展開し、単一の未コメント差分では直接入力を開く。 */
  function setCommentsOpen(button, open, autoCompose = true) {
    const region = controlledElement(button);
    if (!(region instanceof HTMLElement)) return;
    region.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
    if (!open || !autoCompose) return;
    const groups = region.querySelectorAll("[data-diff-comment-id]");
    if (groups.length === 1 && groups[0].dataset.commentCount === "0") {
      const composer = groups[0].querySelector("[data-comment-compose]");
      if (composer instanceof HTMLButtonElement) openComposer(composer);
    }
  }

  /** コメント領域を閉じる操作から、対応する見出しアイコンへ戻す。 */
  function commentToggle(region) {
    return region.closest(".change-block")?.querySelector("[data-diff-comments-toggle]");
  }

  /** 左右比較の縦積み時は、同じ操作要素を先に表示する見出しへ移す。 */
  const narrowComparison = window.matchMedia("(max-width: 820px)");
  const comparisonPairs = document.querySelectorAll(".diff-view-side-by-side .change-pair");
  function placeComparisonActions() {
    const side = narrowComparison.matches ? "old" : "new";
    for (const pair of comparisonPairs) {
      const actions = pair.querySelector(".diff-heading-actions");
      const heading = pair.querySelector(`.change-bubble-${side} > .change-bubble-heading`);
      if (!(actions instanceof HTMLElement) || !(heading instanceof HTMLElement) || actions.parentElement === heading) {
        continue;
      }
      const focused = document.activeElement;
      heading.append(actions);
      if (focused instanceof HTMLElement && actions.contains(focused)) focused.focus({ preventScroll: true });
    }
  }
  placeComparisonActions();
  narrowComparison.addEventListener("change", placeComparisonActions);

  document.addEventListener("click", (event) => {
    if (!(event.target instanceof Element)) return;
    const infoClose = event.target.closest("[data-diff-info-close]");
    if (infoClose) {
      const info = infoClose.closest("[data-diff-info]");
      if (info instanceof HTMLDetailsElement) {
        info.open = false;
        info.querySelector("summary")?.focus();
      }
    }
    // ポップオーバー外の操作では情報を閉じ、他の差分を覆い続けない。
    for (const info of document.querySelectorAll("[data-diff-info][open]")) {
      if (!info.contains(event.target)) info.open = false;
    }

    const toggle = event.target.closest("[data-diff-comments-toggle]");
    if (toggle instanceof HTMLButtonElement) {
      setCommentsOpen(toggle, toggle.getAttribute("aria-expanded") !== "true");
      return;
    }
    const close = event.target.closest("[data-diff-comments-close]");
    if (close) {
      const region = close.closest("[data-diff-comment-region]");
      const button = region && commentToggle(region);
      if (button instanceof HTMLButtonElement) {
        setCommentsOpen(button, false);
        button.focus();
      }
      return;
    }
    const compose = event.target.closest("[data-comment-compose]");
    if (compose instanceof HTMLButtonElement) {
      openComposer(compose);
      return;
    }
    const cancel = event.target.closest("[data-comment-compose-cancel]");
    if (cancel) {
      const form = cancel.closest("form");
      const button = form?.closest("[data-diff-comment-id]")?.querySelector("[data-comment-compose]");
      if (form instanceof HTMLFormElement && button instanceof HTMLButtonElement) {
        form.reset();
        form.hidden = true;
        button.setAttribute("aria-expanded", "false");
        button.focus();
      }
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !(event.target instanceof Element)) return;
    const info = event.target.closest("[data-diff-info][open]");
    if (info instanceof HTMLDetailsElement) {
      info.open = false;
      info.querySelector("summary")?.focus();
      event.preventDefault();
    }
  });

  // コメント操作後の303復帰だけ対象コメントを開き、通常の差分移動や再読込と区別する。
  const url = new URL(window.location.href);
  if (url.searchParams.get("open_comments") === "1") {
    const target = document.getElementById(url.hash.slice(1));
    const card = target?.closest(".change-block");
    const button = card?.querySelector("[data-diff-comments-toggle]");
    if (button instanceof HTMLButtonElement) setCommentsOpen(button, true, false);
    url.searchParams.delete("open_comments");
    window.history.replaceState(null, "", url.href);
  }
})();
