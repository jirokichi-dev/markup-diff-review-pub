/** 通常UIと閲覧専用ZIPのファイル選択を初期化する。 */
(() => {
  const picker = document.querySelector('[data-file-switch]');
  if (!(picker instanceof HTMLDialogElement)) return;

  const { path, exportView, targetUrl } = picker.dataset;
  const catalog = exportView
    ? reviewPackageSwitchEntries
    : JSON.parse(document.querySelector('[data-file-switch-entries]').textContent);
  const entries = catalog.filter(([relativePath]) => relativePath !== path);
  const statusLabels = { added: _("追加"), deleted: _("削除"), modified: _("変更"), unchanged: _("変更なし") };
  const list = picker.querySelector('[data-file-switch-list]');
  const search = picker.querySelector('[data-file-switch-search]');
  const count = picker.querySelector('[data-file-switch-count]');
  const empty = picker.querySelector('[data-file-switch-empty]');
  const original = document.querySelector('[data-original-compare]');
  const confirm = document.querySelector('[data-file-switch-confirm]');
  let pickerTrigger;
  let pendingUrl;

  /** ページ限定の上書きと差分fragmentを除いた同じ画面のURLを作る。
   * @param {string} relativePath 比較対象の相対パス。
   * @param {string} [stem] ZIP内で採番済みのファイル名の共通部分。
   * @returns {string} 画面の内部リンク。
   */
  function fileUrl(relativePath, stem) {
    const view = new URLSearchParams(window.location.search);
    const target = new URL(exportView ? `${stem}-${exportView}.html` : targetUrl, window.location.href);
    if (!exportView) {
      target.searchParams.set('page_path', relativePath);
      target.searchParams.delete('review_info');
      target.searchParams.delete('japanese_inline');
      if (view.get('japanese_inline') === 'beta') target.searchParams.set('japanese_inline', 'beta');
      if (original) target.searchParams.set('original_mode', original.dataset.originalMode);
    } else {
      if (view.get('original_mode') === 'focus') target.searchParams.set('original_mode', 'focus');
      if (exportView === 'original-compare' && view.get('display_mode') === 'unified') {
        target.searchParams.set('display_mode', 'unified');
      }
    }
    if (view.get('review_info') === 'visible') target.searchParams.set('review_info', 'visible');
    return exportView ? `${target.pathname.split('/').at(-1)}${target.search}` : `${target.pathname}${target.search}`;
  }

  /** 現在の検索語と一致する移動先をページ一覧の順序で描画する。 */
  function renderCandidates() {
    const term = search.value.trim().normalize('NFKC').toLowerCase();
    const matches = entries.filter(([relativePath]) => relativePath.normalize('NFKC').toLowerCase().includes(term));
    const rows = matches.map(([relativePath, status, diffCount, stem]) => {
      const row = document.createElement('li');
      const link = document.createElement('a');
      const badge = document.createElement('span');
      const filename = document.createElement('code');
      const summary = document.createElement('span');
      link.href = fileUrl(relativePath, stem);
      badge.className = `status status-${status}`;
      badge.textContent = statusLabels[status];
      filename.textContent = relativePath;
      summary.textContent = _("%(count)s件", { count: diffCount });
      link.append(badge, filename, summary);
      row.append(link);
      return row;
    });
    list.replaceChildren(...rows);
    count.textContent = _("%(count)s件", { count: matches.length });
    empty.hidden = matches.length !== 0;
  }

  /** 保存済みの初期値から変更があるコメント本文を取得する。 */
  function unsavedComments() {
    const fields = document.querySelectorAll(
      '.comment-form textarea[name="body"], [data-original-comment-form] textarea[name="body"], [data-comment-edit-form] textarea[name="body"]',
    );
    return Array.from(fields).filter((field) =>
      field.value.trim() !== field.defaultValue.trim() &&
      !field.closest('[data-comment-edit-form][hidden]'),
    );
  }

  /** ファイル選択と起動元のメニューを閉じてレビュー画面へ戻す。 */
  function closePickerAndMenu() {
    picker.close();
    pickerTrigger?.closest('[data-original-menu]')?.close();
  }

  for (const trigger of document.querySelectorAll('[data-file-switch-open]')) {
    trigger.hidden = entries.length === 0;
    trigger.addEventListener('click', () => {
      pickerTrigger = trigger;
      search.value = '';
      renderCandidates();
      picker.showModal();
    });
  }
  picker.querySelector('[data-file-switch-close]').addEventListener('click', () => picker.close());
  picker.addEventListener('close', () => pickerTrigger?.focus({ preventScroll: true }));
  search.addEventListener('input', renderCandidates);
  search.addEventListener('keydown', (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape') {
      // Chromiumの検索欄は、既定では最初のEscapeを検索語の消去に使う。
      event.preventDefault();
      picker.close();
    } else if (event.key === 'Enter') {
      event.preventDefault();
      list.querySelector('a')?.click();
    }
  });
  list.addEventListener('click', (event) => {
    const link = event.target.closest('a');
    if (!link || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    if (confirm && unsavedComments().length > 0) {
      pendingUrl = link.href;
      confirm.showModal();
      return;
    }
    closePickerAndMenu();
    window.location.assign(link.href);
  });

  if (confirm) {
    const keep = () => {
      confirm.close();
      closePickerAndMenu();
    };
    confirm.querySelector('[data-file-switch-keep]').addEventListener('click', keep);
    confirm.addEventListener('cancel', (event) => {
      event.preventDefault();
      keep();
    });
    confirm.querySelector('[data-file-switch-discard]').addEventListener('click', () => {
      for (const field of unsavedComments()) field.value = field.defaultValue;
      confirm.close();
      closePickerAndMenu();
      window.location.assign(pendingUrl);
    });
  }
})();
