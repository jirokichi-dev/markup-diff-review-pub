/** 編集可能ZIPのコメント変更履歴、IndexedDB保存、JSON返却と画面反映。 */
(() => {
  const baseline = globalThis.reviewResponseBaseline;
  const controls = document.querySelector("[data-review-response-controls]");
  if (!baseline || !controls) return;
  const pagePath = document.body.dataset.reviewPagePath || "";
  const authorInput = controls.querySelector("[data-review-response-author]");
  const saveFile = controls.querySelector("[data-review-response-export]");
  const loadFile = controls.querySelector("[data-review-response-load]");
  const status = controls.querySelector("[data-review-response-status]");
  const storageKey = `${baseline.comparison_id}:${baseline.baseline_sha256}`;
  const targets = new Map(baseline.pages.map(page => [page.page_path, new Set(page.diff_block_ids)]));
  const baselineComments = baseline.pages.flatMap(page => page.comments);
  const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  const operationFields = ["operation_id", "comment_key", "previous_operation_id", "kind", "page_path", "diff_block_id", "body", "author", "timestamp"];
  const drafts = new Map();
  const editing = new Set();
  const editRevisions = new Map();
  let database = null;
  let operations = [];
  let current = new Map();
  let revisions = new Map();
  let busy = false;
  let pendingExport = false;
  let author = "Reviewer";

  class ResponseConflict extends Error {}
  const invalid = () => new ResponseConflict(_("コメントJSONの対象または変更履歴が一致しません。"));
  const message = (value) => { status.textContent = value; };
  const fieldsMatch = (value, fields) => value && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === fields.length && fields.every(field => Object.hasOwn(value, field));

  /** 変更履歴を基準コメントから再生し、各操作の対象・直前更新・値を確認する。 */
  function replay(records) {
    if (!Array.isArray(records)) throw invalid();
    const comments = new Map(baselineComments.map(comment => [comment.comment_key, comment]));
    const previous = new Map();
    const seen = new Set();
    for (const op of records) {
      if (!fieldsMatch(op, operationFields) || typeof op.operation_id !== "string" || !uuidPattern.test(op.operation_id) || seen.has(op.operation_id)
        || !targets.get(op.page_path)?.has(op.diff_block_id)
        || typeof op.comment_key !== "string" || !["add", "edit"].includes(op.kind)
        || op.previous_operation_id !== (previous.get(op.comment_key) || null)
        || typeof op.body !== "string" || !op.body.trim() || op.body.trim() !== op.body || op.body.length > 100000
        || typeof op.timestamp !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(op.timestamp) || !Number.isFinite(Date.parse(op.timestamp))) throw invalid();
      const old = comments.get(op.comment_key);
      if (op.kind === "add") {
        if (old || op.comment_key !== `new-${op.operation_id}` || typeof op.author !== "string" || !op.author.trim() || op.author.length > 200) throw invalid();
        comments.set(op.comment_key, {comment_key: op.comment_key, page_path: op.page_path, diff_block_id: op.diff_block_id,
          body: op.body, author: op.author, status: "open", created_at: op.timestamp, updated_at: op.timestamp});
      } else {
        if (!old || op.author !== null || old.page_path !== op.page_path || old.diff_block_id !== op.diff_block_id) throw invalid();
        comments.set(op.comment_key, {...old, body: op.body, updated_at: op.timestamp});
      }
      previous.set(op.comment_key, op.operation_id);
      seen.add(op.operation_id);
    }
    return {comments, previous};
  }

  /** 現在の履歴と追加の履歴を結合する。同一操作は一度だけ適用する。 */
  function merge(left, right) {
    replay(left);
    replay(right);
    const records = new Map(left.map(op => [op.operation_id, op]));
    for (const op of right) {
      const old = records.get(op.operation_id);
      if (old && operationFields.some(field => old[field] !== op[field])) throw invalid();
      if (!old) records.set(op.operation_id, op);
    }
    const combined = Array.from(records.values());
    replay(combined);
    return combined;
  }

  /** ファイルごとの違いを避けるため、パッケージ識別子をキーとするDBを開く。 */
  function openDatabase() {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open("markup-diff-review-responses", 1);
      request.onupgradeneeded = () => request.result.createObjectStore("responses");
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("IndexedDB is blocked"));
      request.onsuccess = () => resolve(request.result);
    });
  }

  /** 同一トランザクションで現在の履歴を読み、必要なら競合確認後に保存する。 */
  function transact(update) {
    return new Promise((resolve, reject) => {
      const transaction = database.transaction("responses", update ? "readwrite" : "readonly");
      const store = transaction.objectStore("responses");
      const request = store.get(storageKey);
      let record;
      let error;
      request.onsuccess = () => {
        try {
          record = request.result || {operations: [], author: "Reviewer"};
          replay(record.operations);
          if (update) {
            record = update(record);
            store.put(record, storageKey);
          }
        } catch (problem) { error = problem; transaction.abort(); }
      };
      transaction.oncomplete = () => resolve(record);
      transaction.onabort = () => reject(error || transaction.error);
      transaction.onerror = () => reject(error || transaction.error);
    });
  }

  function adopt(records) {
    const state = replay(records);
    operations = records;
    current = state.comments;
    revisions = state.previous;
  }

  function responseBlob(records) {
    const response = {format_version: "1.0", comparison_id: baseline.comparison_id, baseline_sha256: baseline.baseline_sha256, operations: records};
    const blob = new Blob([JSON.stringify(response, null, 2)], {type: "application/json"});
    if (blob.size > 10 * 1024 * 1024) throw new ResponseConflict(_("コメントJSONが大きすぎます。"));
    return blob;
  }

  /** ブラウザ保存を試行し、失敗時もメモリの変更をJSONで返却できるようにする。 */
  async function retain(records) {
    const combined = merge(operations, records);
    responseBlob(combined);
    if (database) {
      try {
        const saved = await transact(existing => {
          const merged = merge(existing.operations, combined);
          responseBlob(merged);
          return {operations: merged, author};
        });
        adopt(saved.operations);
        pendingExport = false;
        message(_("コメントをブラウザに保存した。"));
        return;
      } catch (error) {
        if (error instanceof ResponseConflict) throw error;
        database.close();
        database = null;
      }
    }
    adopt(combined);
    pendingExport = true;
    message(_("ブラウザに保存できない。移動前にコメントJSONを保存してください。"));
  }

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  function button(label, className = "secondary") {
    const value = element("button", label, className);
    value.type = "button";
    return value;
  }
  function commentsFor(diffId) {
    return Array.from(current.values()).filter(comment => comment.page_path === pagePath && comment.diff_block_id === diffId);
  }
  function pageCount(path) {
    return Array.from(current.values()).filter(comment => comment.page_path === path).length;
  }
  function japaneseTime(value) {
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return value;
    // 通常UIのJST表示（秒省略）を同じ固定タイムゾーンで再現する。
    const jst = new Date(date.getTime() + 9 * 60 * 60 * 1000).toISOString();
    return `${jst.slice(0, 10).replaceAll("-", "/")} ${jst.slice(11, 16)} JST`;
  }
  function timeDetails(comment) {
    const list = element("dl", undefined, "comment-meta");
    for (const [label, value] of [[_("作成日時"), comment.created_at], [_("更新日時"), comment.updated_at]]) {
      const row = element("div");
      const dd = element("dd");
      const time = element("time", japaneseTime(value));
      time.dateTime = value;
      dd.append(time);
      row.append(element("dt", label), dd);
      list.append(row);
    }
    return list;
  }

  function draftKey(diffId, comment) { return comment?.comment_key || `compose:${diffId}`; }
  /** 差分への新規投稿・既存本文編集のローカルフォームを生成する。 */
  function commentForm(diffId, comment, className) {
    const key = draftKey(diffId, comment);
    const form = element("form", undefined, className);
    if (comment) form.setAttribute("data-comment-edit-form", "");
    const textarea = element("textarea");
    textarea.name = "body";
    textarea.rows = 2;
    textarea.required = true;
    textarea.maxLength = 100000;
    textarea.setAttribute("aria-label", _("コメント本文"));
    textarea.defaultValue = comment?.body || "";
    textarea.value = drafts.get(key) ?? textarea.defaultValue;
    textarea.addEventListener("input", () => {
      if (textarea.value === textarea.defaultValue) drafts.delete(key);
      else drafts.set(key, textarea.value);
    });
    const save = button(comment ? _("保存") : _("コメントを保存"), "");
    save.type = "submit";
    const cancel = button(_("キャンセル"));
    if (!comment) cancel.setAttribute("data-comment-compose-cancel", "");
    cancel.addEventListener("click", () => {
      drafts.delete(key);
      editing.delete(key);
      editRevisions.delete(key);
      if (!comment && form.classList.contains("comment-form")) form.hidden = true;
      render();
    });
    const actions = element("div", undefined, comment ? "comment-edit-actions" : "diff-comment-form-actions");
    actions.append(save, cancel);
    form.append(textarea, actions);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (busy) return;
      const body = textarea.value.trim();
      if (!body) { message(_("コメント本文が必要です。")); return; }
      if (!comment && !authorInput.value.trim()) { message(_("投稿者名を入力してください。")); authorInput.focus(); return; }
      if (comment && editRevisions.get(comment.comment_key) !== (revisions.get(comment.comment_key) || null)) {
        message(_("コメントの変更が競合した。入力を確認してください。"));
        return;
      }
      const operationId = crypto.randomUUID();
      const op = {operation_id: operationId, comment_key: comment?.comment_key || `new-${operationId}`,
        previous_operation_id: comment ? revisions.get(comment.comment_key) || null : null,
        kind: comment ? "edit" : "add", page_path: pagePath, diff_block_id: diffId,
        body, author: comment ? null : authorInput.value.trim(), timestamp: new Date().toISOString()};
      busy = true;
      save.disabled = true;
      author = authorInput.value.trim() || "Reviewer";
      try {
        // 画面のコメントが他タブの状態と異なれば、変更を上書きせず入力を残す。
        if (comment && current.get(comment.comment_key) !== comment) {
          const latest = current.get(comment.comment_key);
          if (!latest || latest.updated_at !== comment.updated_at || latest.body !== comment.body) throw invalid();
        }
        await retain([...operations, op]);
        drafts.delete(key);
        editing.delete(key);
        editRevisions.delete(key);
        render();
      } catch (error) {
        message(error.message || _("コメントを保存できませんでした。"));
      } finally { busy = false; save.disabled = false; }
    });
    return form;
  }

  /** ユーザー本文・投稿者はDOMの文字列として表示する。 */
  function commentCard(comment, original) {
    const card = element("article", undefined, original ? "original-comment" : "comment-item");
    card.setAttribute("data-comment-item", "");
    card.dataset.commentId = comment.comment_key;
    card.dataset.commentStatus = comment.status;
    const view = element("div");
    view.setAttribute("data-comment-view", "");
    const body = element("p");
    body.append(element("strong", comment.author || "Reviewer"), document.createTextNode(": "), element("span", comment.body, "comment-body"));
    view.append(body, element("span", comment.status === "open" ? _("未解決（open）") : _("解決済み（resolved）"), `comment-status comment-status-${comment.status}`), timeDetails(comment));
    const edit = button(_("編集"), "secondary comment-action");
    const form = commentForm(comment.diff_block_id, comment, "comment-edit-form");
    form.hidden = !editing.has(comment.comment_key);
    edit.hidden = !form.hidden;
    view.hidden = !form.hidden;
    edit.addEventListener("click", () => {
      editing.add(comment.comment_key);
      editRevisions.set(comment.comment_key, revisions.get(comment.comment_key) || null);
      form.hidden = false;
      view.hidden = true;
      edit.hidden = true;
      form.querySelector("textarea").focus();
    });
    card.append(view, edit, form);
    return card;
  }

  /** 既存の差分コメント領域に、件数と作成・編集操作を配置する。 */
  function renderDetail() {
    for (const group of document.querySelectorAll("[data-diff-comment-id]")) {
      const diffId = group.dataset.diffCommentId;
      const comments = commentsFor(diffId);
      group.dataset.commentCount = String(comments.length);
      const heading = group.querySelector(".diff-comment-heading h3");
      if (heading?.firstChild) heading.firstChild.textContent = _("コメント (%(count)s)", {count: comments.length});
      group.querySelector(".comment-list")?.remove();
      group.querySelector("p.empty")?.remove();
      group.querySelector("form.comment-form")?.remove();
      group.querySelector("[data-comment-compose]")?.remove();
      const list = element("div", undefined, "comment-list");
      list.append(...comments.map(comment => commentCard(comment, false)));
      const form = commentForm(diffId, null, "comment-form");
      form.id = `${group.closest("[data-diff-comment-region]").id}-response-${Array.from(group.parentElement.children).indexOf(group)}`;
      form.hidden = !drafts.has(draftKey(diffId));
      const compose = button(_("コメントを書く"), "secondary diff-comment-compose");
      compose.setAttribute("data-comment-compose", "");
      compose.setAttribute("aria-controls", form.id);
      compose.setAttribute("aria-expanded", String(!form.hidden));
      group.querySelector(".diff-comment-heading-actions").prepend(compose);
      group.append(list, form);
    }
    for (const target of document.querySelectorAll("[data-diff-comment-count][data-diff-id]")) {
      target.dataset.diffCommentCount = String(commentsFor(target.dataset.diffId).length);
    }
    for (const toggle of document.querySelectorAll("[data-diff-comments-toggle]")) {
      const region = document.getElementById(toggle.getAttribute("aria-controls"));
      const count = Array.from(region?.querySelectorAll("[data-diff-comment-id]") || []).reduce((sum, group) => sum + Number(group.dataset.commentCount), 0);
      const label = _("コメント (%(count)s)", {count});
      toggle.setAttribute("aria-label", label);
      toggle.title = label;
      toggle.querySelector(".diff-comment-badge")?.remove();
      if (count) {
        const badge = element("span", String(count), "diff-comment-badge");
        badge.setAttribute("aria-hidden", "true");
        toggle.append(badge);
      }
    }
    document.dispatchEvent(new Event("review-response-counts-changed"));
  }

  const originalCompare = document.querySelector("[data-original-compare]");
  /** 元画面比較の現在選択されている差分だけに編集可能コメントを反映する。 */
  function renderOriginal() {
    if (!originalCompare) return;
    const diffId = originalCompare.dataset.reviewResponseDiff;
    if (!diffId) return;
    const comments = commentsFor(diffId);
    originalCompare.querySelector("[data-original-comment-count]").textContent = String(comments.length);
    const list = originalCompare.querySelector("[data-original-comment-list]");
    const form = commentForm(diffId, null, "original-comment-form");
    form.setAttribute("data-original-comment-form", "");
    list.replaceChildren(...comments.map(comment => commentCard(comment, true)), form);
  }
  originalCompare?.addEventListener("review-response-selection", renderOriginal);

  function render() {
    for (const count of document.querySelectorAll("[data-review-current-count]")) count.textContent = String(pageCount(pagePath));
    for (const count of document.querySelectorAll("[data-review-count-page]")) count.textContent = String(pageCount(count.dataset.reviewCountPage));
    for (const count of document.querySelectorAll("[data-review-total-count]")) count.textContent = String(current.size);
    renderDetail();
    renderOriginal();
  }

  saveFile.addEventListener("click", () => {
    let blob;
    try { blob = responseBlob(operations); }
    catch (error) { message(error.message); return; }
    const url = URL.createObjectURL(blob);
    const link = element("a");
    link.href = url;
    link.download = `review-comments-${baseline.comparison_id}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    pendingExport = false;
    message(_("コメントJSONのダウンロードを確認してください。"));
  });
  loadFile.addEventListener("change", async () => {
    if (busy || !loadFile.files?.length) return;
    busy = true;
    try {
      const file = loadFile.files[0];
      if (file.size > 10 * 1024 * 1024) throw new Error(_("コメントJSONが大きすぎます。"));
      const response = JSON.parse(await file.text());
      if (!fieldsMatch(response, ["format_version", "comparison_id", "baseline_sha256", "operations"])
        || response.format_version !== "1.0" || response.comparison_id !== baseline.comparison_id || response.baseline_sha256 !== baseline.baseline_sha256) throw invalid();
      author = authorInput.value.trim() || "Reviewer";
      await retain(response.operations);
      render();
      if (database) message(_("コメントJSONを読み込んだ。"));
    } catch (error) { message(error.message || _("コメントJSONを読み込めませんでした。")); }
    finally { busy = false; loadFile.value = ""; }
  });
  window.addEventListener("beforeunload", event => {
    if (drafts.size || pendingExport || busy) { event.preventDefault(); event.returnValue = ""; }
  });
  window.addEventListener("focus", async () => {
    if (!database || busy) return;
    try {
      const record = await transact();
      if (JSON.stringify(record.operations) !== JSON.stringify(operations)) {
        adopt(merge(operations, record.operations));
        render();
      }
    } catch (error) { message(error.message || _("コメントを読み込めませんでした。")); }
  });

  (async () => {
    adopt([]);
    try {
      database = await openDatabase();
      const record = await transact();
      adopt(record.operations);
      author = record.author || "Reviewer";
      message(_("コメントをブラウザに保存できる。"));
    } catch {
      database?.close();
      database = null;
      message(_("ブラウザに保存できない。移動前にコメントJSONを保存してください。"));
    }
    authorInput.value = author;
    for (const control of [authorInput, saveFile, loadFile]) control.disabled = false;
    render();
  })();
})();
