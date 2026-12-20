(() => {
  'use strict';
  const launch = document.querySelector('[data-scholar-launch]');
  const dialog = document.getElementById('scholar-dialog');
  if (!launch || !dialog || typeof dialog.showModal !== 'function') return;
  const form = document.getElementById('scholar-form');
  const status = document.getElementById('scholar-status');
  const result = dialog.querySelector('.scholar-result');
  const submit = form.querySelector('[type="submit"]');
  let selected = '';
  const source = location.pathname;
  const confirm = form.elements.confirm_share;
  const fields = [form.elements.title, form.elements.text, form.elements.question];
  const reader = document.querySelector('[data-learning-reader]');
  let documentUrl = '';
  let version = '';
  let busy = false;
  let requestId = null;
  let previousPayload = '';
  let selectedSourceUrl = '';
  function requireConfirmation() {
    confirm.checked = false;
    result.hidden = true;
    status.textContent = '';
  }
  fields.forEach(field => field.addEventListener('input', requireConfirmation));
  launch.hidden = false;
  document.addEventListener('selectionchange', () => {
    if (dialog.open) return;
    const selection = window.getSelection();
    if (!selection || !selection.rangeCount || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    const main = document.getElementById('main');
    if (main && main.contains(range.startContainer) && main.contains(range.endContainer)) {
      selected = selection.toString().trim();
      const start = range.startContainer.nodeType === Node.ELEMENT_NODE ? range.startContainer : range.startContainer.parentElement;
      const end = range.endContainer.nodeType === Node.ELEMENT_NODE ? range.endContainer : range.endContainer.parentElement;
      const chapter = start?.closest('[data-learning-section]');
      selectedSourceUrl = chapter && chapter.dataset.sourceUrl === end?.closest('[data-learning-section]')?.dataset.sourceUrl ? chapter.dataset.sourceUrl : '';
    }
  });
  launch.addEventListener('click', () => {
    if (busy) return;
    if (!form.elements.title.value) {
      form.elements.title.value = (document.querySelector('main h1')?.textContent || document.title).trim().slice(0, 200);
    }
    if (selected) {
      form.elements.text.value = selected;
      selected = '';
    }
    documentUrl = selectedSourceUrl || reader?.dataset.sourceUrl || '';
    version = reader?.dataset.version || '';
    const shown = documentUrl || location.origin + source;
    dialog.querySelector('.scholar-source').textContent = '来源 ' + shown + (version ? ' · 文档版本 ' + version : '');
    requireConfirmation();
    dialog.showModal();
    (form.elements.text.value ? form.elements.question : form.elements.text).focus();
  });
  dialog.querySelector('.scholar-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => launch.focus());
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || !form.reportValidity()) return;
    const payload = { title: form.elements.title.value.trim(), text: form.elements.text.value.trim(), question: form.elements.question.value.trim(), source_path: source };
    if (reader) {
      payload.document_url = documentUrl;
      payload.document_version = version;
    }
    if (!payload.title || !payload.text || payload.text.length > 12000 || !payload.question || payload.question.length > 2000) {
      status.textContent = '请填写标题、原文和问题。原文最多 12,000 字，问题最多 2,000 字。';
      return;
    }
    const signature = JSON.stringify(payload);
    if (!window.crypto?.randomUUID) {
      status.textContent = '当前环境无法生成请求编号，请在本机或安全连接中打开。内容已保留。';
      return;
    }
    if (!requestId || signature !== previousPayload) requestId = crypto.randomUUID();
    previousPayload = signature;
    busy = true;
    fields.forEach(field => { field.readOnly = true; });
    launch.disabled = true;
    confirm.disabled = true;
    submit.disabled = true;
    form.setAttribute('aria-busy', 'true');
    status.textContent = '正在创建研究对话…';
    result.hidden = true;
    try {
      const response = await fetch('/api/scholar/import', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': window.IELTS_CSRF?.token || '' },
        body: JSON.stringify({ ...payload, request_id: requestId }), signal: AbortSignal.timeout(30000)
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '创建失败，请重试。');
      if (new URL(data.url, location.href).origin !== new URL(result.href).origin) {
        throw new Error('对话地址与预览不一致，请核对服务配置。');
      }
      result.href = data.url;
      result.hidden = false;
      status.textContent = '研究对话已创建，原文和问题已保存。点击「打开研究对话」继续。';
      result.focus();
    } catch (error) {
      status.textContent = error.name === 'TimeoutError' ? '连接超时，内容仍保留在这里，请重试。' : error.message || '暂时无法连接，请重试。';
    } finally {
      busy = false;
      fields.forEach(field => { field.readOnly = false; });
      launch.disabled = false;
      confirm.disabled = false;
      submit.disabled = false;
      form.removeAttribute('aria-busy');
    }
  });
})();
