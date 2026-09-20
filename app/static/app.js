/* KITAPBU: deliberately small, dependency-free browser behaviour. */
(() => {
  'use strict';
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
  let toastTimer;
  const api = async (url, options = {}) => {
    const controller = new AbortController();
    const cancel = () => controller.abort();
    if (options.signal?.aborted) controller.abort();
    options.signal?.addEventListener('abort', cancel, { once: true });
    const timer = setTimeout(() => controller.abort(), options.timeout || 90000);
    const headers = new Headers(options.headers || {});
    headers.set('Accept', 'application/json');
    headers.set('X-CSRF-Token', csrf);
    let body = options.body;
    if (body && !(body instanceof FormData) && typeof body !== 'string') {
      headers.set('Content-Type', 'application/json');
      body = JSON.stringify(body);
    }
    try {
      const response = await fetch(url, { ...options, body, headers, credentials: 'same-origin', signal: controller.signal });
      let result;
      try { result = await response.json(); }
      catch { throw new Error('Не удалось получить ответ. Попробуйте ещё раз.'); }
      if (!response.ok) {
        const detail = result.detail;
        const message = typeof detail === 'string' ? detail :
          Array.isArray(detail) ? detail.map(item => item.msg || 'Проверьте введённые данные').join('. ') :
            'Не удалось выполнить действие. Попробуйте ещё раз.';
        throw new Error(message);
      }
      return result;
    } catch (error) {
      if (options.signal?.aborted) throw error;
      if (error.name === 'AbortError') throw new Error('Ответ занял слишком много времени. Попробуйте ещё раз.');
      if (error instanceof TypeError) throw new Error('Нет связи с приложением. Проверьте соединение и попробуйте ещё раз.');
      throw error;
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener('abort', cancel);
    }
  };
  const toast = message => {
    const node = document.getElementById('toast');
    if (!node) return;
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 6500);
  };
  const busy = async (button, label, action) => {
    if (button.disabled) return;
    const oldText = button.textContent;
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.textContent = label;
    try { return await action(); }
    finally {
      button.textContent = oldText;
      button.disabled = false;
      button.removeAttribute('aria-busy');
    }
  };
  const openDialog = id => {
    const dialog = document.getElementById(id);
    if (dialog && !dialog.open) dialog.showModal();
  };
  const showError = (id, error) => {
    const element = document.getElementById(id);
    if (!element) return toast(error.message || String(error));
    element.textContent = error.message || String(error);
    element.hidden = false;
  };
  async function streamAdaptation(url, onEvent, options = {}) {
    const controller = new AbortController();
    const cancel = () => controller.abort();
    if (options.signal?.aborted) controller.abort();
    options.signal?.addEventListener('abort', cancel, { once: true });
    const timer = setTimeout(() => controller.abort(), 90000);
    try {
      const response = await fetch(url, { method: 'POST', credentials: 'same-origin',
        headers: { 'X-CSRF-Token': csrf }, signal: controller.signal });
      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.detail || 'Не удалось подобрать подсказки.');
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let pending = '';
      let result;
      while (true) {
        const { value, done } = await reader.read();
        pending += decoder.decode(value, { stream: !done });
        const lines = pending.split('\n');
        pending = lines.pop();
        for (const line of lines) {
          if (!line.trim()) continue;
          const event = JSON.parse(line);
          if (event.type === 'error') throw new Error(event.detail);
          if (event.type === 'result') result = event.result;
          else onEvent(event);
        }
        if (done) break;
      }
      if (!result) throw new Error('Соединение прервалось. Попробуйте ещё раз.');
      return result;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('Ответ занял слишком много времени. Попробуйте ещё раз.');
      throw error;
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener('abort', cancel);
    }
  }
  window.Kitap = { api, toast, busy, openDialog, showError, streamAdaptation };
  async function refreshProviderStatus() {
    if (document.hidden) return;
    try {
      const status = await api('/api/status', { timeout: 10000 });
      const notice = document.getElementById('provider-notice');
      if (notice) {
        // Same rule as base.html, so the poll cannot wipe a warning the server rendered.
        notice.hidden = !status.offline && !status.external;
        notice.textContent = status.message || '';
        notice.classList.toggle('is-external', Boolean(status.external));
      }
    } catch { /* Reading stays available while connectivity recovers. */ }
  }
  setInterval(refreshProviderStatus, 30000);

  let shelfPageLoading = false;
  const loadShelfPage = async (url, updateHistory = true) => {
    if (shelfPageLoading) return;
    const currentShelf = document.querySelector('.own-library');
    const currentPagination = currentShelf?.querySelector('.shelf-pagination');
    if (!currentShelf || !currentPagination) return window.location.assign(url);
    const paginationTop = currentPagination.getBoundingClientRect().top;
    shelfPageLoading = true;
    currentShelf.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'text/html' } });
      if (!response.ok) throw new Error('Shelf page request failed');
      const nextDocument = new DOMParser().parseFromString(await response.text(), 'text/html');
      const nextShelf = nextDocument.querySelector('.own-library');
      if (!nextShelf) throw new Error('Shelf was not found in the response');
      currentShelf.replaceWith(nextShelf);
      const nextPagination = nextShelf.querySelector('.shelf-pagination');
      if (nextPagination) window.scrollBy(0, nextPagination.getBoundingClientRect().top - paginationTop);
      if (updateHistory) history.pushState({ shelfPage: true }, '', url);
    } catch {
      window.location.assign(url);
    } finally {
      shelfPageLoading = false;
      document.querySelector('.own-library')?.removeAttribute('aria-busy');
    }
  };

  if (document.querySelector('.shelf-pagination')) {
    history.replaceState({ ...(history.state || {}), shelfPage: true }, '', window.location.href);
    history.scrollRestoration = 'manual';
  }
  document.addEventListener('click', event => {
    const link = event.target.closest('.shelf-pagination a');
    if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    loadShelfPage(link.href);
  });
  document.addEventListener('submit', event => {
    const form = event.target.closest('.shelf-pagination form');
    if (!form) return;
    event.preventDefault();
    const url = new URL(form.action, window.location.href);
    url.search = new URLSearchParams(new FormData(form)).toString();
    loadShelfPage(url.href);
  });
  window.addEventListener('popstate', event => {
    if (event.state?.shelfPage && window.location.pathname === '/') loadShelfPage(window.location.href, false);
  });

  document.querySelectorAll('[data-open-dialog]').forEach(button => button.addEventListener('click', () => openDialog(button.dataset.openDialog)));
  document.addEventListener('click', event => {
    if (event.target.closest('[data-open-upload]')) openDialog('upload-dialog');
  });
  document.querySelectorAll('[data-close-dialog]').forEach(button => button.addEventListener('click', () => button.closest('dialog')?.close()));
  document.querySelectorAll('dialog').forEach(dialog => {
    let startedOutside = false;
    const outside = event => {
      const bounds = dialog.getBoundingClientRect();
      return event.target === dialog && (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom);
    };
    // A text selection may start in a dialog and end on its backdrop.
    // Only a deliberate backdrop press and release dismisses the dialog.
    dialog.addEventListener('pointerdown', event => { startedOutside = outside(event); });
    dialog.addEventListener('pointercancel', () => { startedOutside = false; });
    dialog.addEventListener('close', () => { startedOutside = false; });
    dialog.addEventListener('click', event => {
      const shouldClose = startedOutside && outside(event);
      startedOutside = false;
      if (shouldClose) dialog.close();
    });
  });

  let documentToDelete;
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-delete-doc]');
    if (!button) return;
    documentToDelete = Number(button.dataset.deleteDoc);
    document.getElementById('delete-document-name').textContent = button.dataset.docTitle;
    document.getElementById('delete-document-error').hidden = true;
    openDialog('delete-document-dialog');
  });
  document.getElementById('delete-document-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    document.getElementById('delete-document-error').hidden = true;
    try {
      await busy(event.submitter, 'Удаляем…', async () => {
        await api(`/api/documents/${documentToDelete}`, { method: 'DELETE' });
        window.location.reload();
      });
    } catch (error) { showError('delete-document-error', error); }
  });

  let documentToOpen;
  document.addEventListener('click', event => {
    const link = event.target.closest('[data-read-doc]');
    if (!link) return;
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    documentToOpen = Number(link.dataset.readDoc);
    document.getElementById('session-document').textContent = link.dataset.docTitle;
    document.getElementById('session-error').hidden = true;
    openDialog('session-dialog');
  });
  document.getElementById('session-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    const isolated = new FormData(event.target).get('reading-mode') === 'isolated';
    document.getElementById('session-error').hidden = true;
    try {
      await busy(button, 'Открываем…', async () => {
        await api('/api/sessions', { method: 'POST', body: { doc_id: documentToOpen, isolated, restart: isolated } });
        window.location.assign(`/read/${documentToOpen}`);
      });
    } catch (error) { showError('session-error', error); }
  });

  const fileInput = document.getElementById('upload-files');
  document.getElementById('upload-ocr')?.addEventListener('change', event => {
    document.getElementById('upload-ocr-note').textContent = event.target.value === 'yandex'
      ? 'Изображения и страницы сканов отправляются в Яндекс для распознавания.'
      : 'Фотографии и сканы распознаются на компьютере, где запущено приложение.';
  });
  fileInput?.addEventListener('change', () => {
    const names = Array.from(fileInput.files).map(file => file.name);
    document.getElementById('upload-file-list').textContent = names.join(' · ');
  });
  let uploadPending = false;
  document.getElementById('upload-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (uploadPending) return;
    const form = event.target;
    const files = Array.from(fileInput.files);
    const content = form.elements.text.value.trim();
    document.getElementById('upload-error').hidden = true;
    if (!files.length && !content) return showError('upload-error', new Error('Выберите файл или вставьте текст.'));
    if (files.reduce((size, file) => size + file.size, 0) > 20 * 1024 * 1024) return showError('upload-error', new Error('Суммарный размер файлов должен быть не больше 20 МБ.'));
    if (files.length && content) return showError('upload-error', new Error('Добавьте файлы или вставленный текст — по отдельности.'));
    const payload = new FormData();
    payload.append('title', form.elements.title.value.trim());
    payload.append('genre', form.elements.genre.value);
    payload.append('ocr_provider', form.elements.ocr_provider.value);
    if (content) payload.append('text', content);
    for (const file of files) payload.append('files', file);
    const needsRecognition = files.some(file => !/\.txt$/i.test(file.name));
    const status = document.getElementById('upload-status');
    const statusMessage = document.getElementById('upload-status-message');
    const statusElapsed = document.getElementById('upload-status-elapsed');
    const statusNote = document.getElementById('upload-status-note');
    const startedAt = Date.now();
    const updateElapsed = () => {
      const seconds = Math.floor((Date.now() - startedAt) / 1000);
      statusElapsed.textContent = `Прошло ${seconds} с.`;
      statusNote.hidden = !needsRecognition || seconds < 20;
    };
    uploadPending = true;
    statusMessage.textContent = needsRecognition ? 'Распознаём фотографии и страницы…' : 'Готовим текст для чтения…';
    updateElapsed();
    status.hidden = false;
    const elapsedTimer = setInterval(updateElapsed, 1000);
    try {
      await busy(event.submitter || form.querySelector('[type="submit"]'), needsRecognition ? 'Распознаём…' : 'Готовим текст…', async () => {
        const result = await api('/api/documents', { method: 'POST', body: payload, timeout: 95000 });
        statusMessage.textContent = needsRecognition ? 'Текст распознан. Открываем чтение…' : 'Текст готов. Открываем чтение…';
        statusNote.hidden = true;
        window.location.assign(`/read/${result.doc_id}`);
      });
    } catch (error) {
      status.hidden = true;
      showError('upload-error', error);
    } finally {
      clearInterval(elapsedTimer);
      uploadPending = false;
    }
  });
})();
