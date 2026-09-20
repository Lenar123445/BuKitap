(() => {
  'use strict';
  const initial = document.getElementById('reader-data');
  if (!initial || !window.Kitap) return;
  const { api, toast, busy } = window.Kitap;
  const $ = id => document.getElementById(id);
  const create = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  };
  const cpLength = text => Array.from(text).length;
  const cpSlice = (text, start, end) => Array.from(text).slice(start, end).join('');
  let data;
  try { data = JSON.parse(initial.textContent); }
  catch { toast('Не удалось открыть подсказки. Обновите страницу.'); return; }
  const docId = data.document?.id || Number(location.pathname.split('/').pop());
  let pageNo = Number(data.page_no) || 1;
  let pageCount = Number(data.page_count || data.document?.page_count) || 1;
  let activeSelection = null;
  let selectionTimer;
  let menuAnchor;
  let adaptationTimer;
  let adaptationController;
  let adaptationRequested = false;
  let pageLoading = false;
  let pageEpoch = 0;
  let drawerEpoch = 0;
  let selectionController;
  let originalEpoch = 0;
  let quizViewEpoch = 0;
  let quiz = { questions: [], index: 0, results: [], done: false, pending: false };
  let preparedQuiz = null;
  let quizPreparationTimer;
  let waitingForQuiz = false;
  const textRoot = $('reading-text');
  const menu = $('selection-menu');
  const drawer = $('result-drawer');
  let fontSize = 21;
  try { fontSize = Math.max(17, Math.min(29, Number(localStorage.getItem('kitapbu-font-size')) || (innerWidth < 560 ? 20 : 21))); } catch { /* Private browsing may disable storage. */ }
  textRoot.style.setProperty('--reader-size', `${fontSize}px`);

  function paragraphs() { return data.analysis?.paragraphs || []; }
  function pageText() {
    if (typeof data.analysis?.text === 'string') return data.analysis.text;
    if (typeof data.analysis?.raw_text === 'string') return data.analysis.raw_text;
    if (typeof data.raw_text === 'string') return data.raw_text;
    let result = '';
    for (const paragraph of paragraphs()) {
      const offset = Number(paragraph.start ?? cpLength(result));
      if (offset > cpLength(result)) result += '\n'.repeat(offset - cpLength(result));
      result += paragraph.text;
    }
    return result;
  }
  function normalizeParagraphs() {
    let cursor = 0;
    for (const paragraph of paragraphs()) {
      paragraph.start = Number(paragraph.start ?? cursor);
      paragraph.end = Number(paragraph.end ?? (paragraph.start + cpLength(paragraph.text)));
      cursor = paragraph.end + 2;
    }
  }
  function updateScores(state) {
    if (!state) return;
    for (const axis of ['concrete', 'gist', 'grammar']) {
      const score = Math.round(Math.max(0, Math.min(1, Number(state[`rate_${axis}`] ?? 0.5))) * 100);
      $(`score-${axis}`).textContent = `${score}%`;
      $(`bar-${axis}`).style.width = `${score}%`;
    }
    // Rounded, not floored: a manual B1 (3.0) must survive the first wrong answer (2.85).
    const index = Math.min(5, Math.max(0, Math.round(Number(state.level) || 2) - 1));
    $('reader-level').textContent = ['A1', 'A2', 'B1', 'B2', 'C1', 'C2'][index];
    $('session-mode').textContent = state.isolated ? 'Отдельный прогресс' : '';
  }
  function showNotice(message) {
    $('reader-notice').textContent = message;
    $('reader-notice').hidden = !message;
  }
  function hideMenu() { menu.hidden = true; menuAnchor = null; activeSelection = null; }
  function closeDrawer() {
    drawerEpoch += 1;
    selectionController?.abort();
    selectionController = null;
    drawer.hidden = true;
    document.body.classList.remove('drawer-open');
  }
  function openDrawer(title, selected = '') {
    clearTimeout(selectionTimer);
    selectionController?.abort();
    selectionController = null;
    drawerEpoch += 1;
    $('drawer-title').textContent = title;
    $('drawer-content').replaceChildren();
    if (selected) $('drawer-content').append(create('p', 'drawer-selected', selected));
    drawer.hidden = false;
    document.body.classList.add('drawer-open');
    hideMenu();
    return drawerEpoch;
  }
  function loadingDrawer() {
    const node = create('div', 'drawer-loading');
    node.append(create('span', 'loading-dot'), create('span', '', 'Ищем понятное объяснение…'));
    $('drawer-content').append(node);
    return node;
  }
  function renderPage() {
    normalizeParagraphs();
    textRoot.classList.remove('is-comparing');
    activeSelection = null;
    hideMenu();
    closeDrawer();
    textRoot.replaceChildren();
    for (const [index, paragraph] of paragraphs().entries()) {
      const p = create('p', '', '');
      p.dataset.paragraph = String(index);
      p.dataset.start = String(paragraph.start);
      p.dataset.end = String(paragraph.end);
      let cursor = 0;
      const characters = Array.from(paragraph.text);
      const tokens = [...(paragraph.tokens || [])].sort((a, b) => a.start - b.start);
      for (const token of tokens) {
        const start = Number(token.start) - paragraph.start;
        const end = Number(token.end) - paragraph.start;
        if (start < cursor || end > characters.length || start < 0 || end <= start) continue;
        p.append(document.createTextNode(characters.slice(cursor, start).join('')));
        const word = create('span', `word level-${Math.max(1, Math.min(6, Number(token.level) || 1))}${token.unknown ? ' unknown' : ''}`, characters.slice(start, end).join(''));
        word.dataset.offset = String(token.start);
        word.dataset.end = String(token.end);
        word.tabIndex = 0;
        word.setAttribute('role', 'button');
        word.setAttribute('aria-label', `${token.surface}: перевод и разбор`);
        p.append(word);
        cursor = end;
      }
      p.append(document.createTextNode(characters.slice(cursor).join('')));
      textRoot.append(p);
    }
    renderGlosses();
    $('page-number').textContent = pageNo;
    $('page-count').textContent = pageCount;
    $('sidebar-page').textContent = pageNo;
    $('bottom-counter').textContent = `${pageNo} / ${pageCount}`;
    $('reading-progress-fill').style.width = `${(pageNo / pageCount) * 100}%`;
    $('previous-page').disabled = pageNo <= 1;
    $('next-page').textContent = pageNo >= pageCount ? 'Завершить с вопросами ✓' : 'Далее с вопросами →';
    $('next-page-direct').textContent = pageNo >= pageCount ? 'Завершить без вопросов' : 'Далее без вопросов →';
    $('page-jump').value = pageNo;
    $('page-jump').max = pageCount;
    updateScores(data.state);
    clearAdaptation();
    showingAdapted = false;
    if (adaptationRequested && data.adaptation) renderAdaptation(data.adaptation);
  }
  function clearAdaptation() {
    originalEpoch += 1;
    $('adaptation-panel').hidden = true;
    $('adaptation-panel').replaceChildren();
    $('page-glosses').hidden = true;
    $('page-glosses').replaceChildren();
    textRoot.querySelectorAll('.paragraph-hints').forEach(element => element.remove());
    $('reading-state').textContent = 'Оригинальный текст';
    showNotice('');
  }
  // Mirrors the server's _informative(): a gloss that repeats the word explains nothing.
  function informative(token) {
    const translation = String(token.translation_ru || '').trim().toLowerCase();
    if (translation.length < 2) return false;
    const lemma = String(token.lemma || '').toLowerCase();
    const transliterated = lemma.replace(/[әөүҗңһ]/g, ch => ({ 'ә': 'а', 'ө': 'о', 'ү': 'у', 'җ': 'ж', 'ң': 'н', 'һ': 'х' })[ch]);
    return ![lemma, String(token.surface || '').toLowerCase(), transliterated].includes(translation);
  }
  function hardWords() {
    const tokens = paragraphs().flatMap(paragraph => paragraph.tokens || []).filter(informative);
    const above = threshold => tokens.filter(token => (Number(token.level) || 6) > threshold);
    const knobs = data.knobs || {};
    const glosses = above(Number(knobs.lexical_threshold ?? 3));
    return glosses.length ? glosses : above(Number(knobs.level ?? 2));
  }
  function within(p) {
    const start = Number(p.dataset.start);
    const end = Number(p.dataset.end);
    return item => Number(item.start) >= start && Number(item.start) < end;
  }
  function shownGlosses(p) {
    const block = p.nextElementSibling?.matches('.paragraph-glosses') ? p.nextElementSibling : null;
    const keys = new Set();
    block?.querySelectorAll('.gloss-item').forEach(item => keys.add(`${item.firstElementChild.textContent}:${item.lastElementChild.textContent}`));
    return { block, keys };
  }
  function renderGlosses() {
    const glosses = hardWords();
    for (const p of textRoot.querySelectorAll('p[data-paragraph]')) {
      const content = glossNodes(glosses.filter(within(p)));
      if (!content.childNodes.length) continue;
      const block = create('aside', 'paragraph-glosses');
      block.lang = 'ru';
      block.setAttribute('aria-label', 'Переводы сложных слов');
      block.append(content);
      p.after(block);
    }
  }
  function glossNodes(glosses = [], morphHints = [], seen = new Set()) {
    const fragment = document.createDocumentFragment();
    const list = create('div', 'gloss-list');
    for (const gloss of glosses) {
      const surface = gloss.surface || gloss.lemma || gloss.word;
      const translation = gloss.translation_ru || gloss.translation || gloss.meaning;
      if (!surface || !translation || seen.has(`${surface}:${translation}`)) continue;
      seen.add(`${surface}:${translation}`);
      const item = create('div', 'gloss-item');
      item.append(create('strong', '', surface), create('span', '', translation));
      list.append(item);
    }
    if (list.childElementCount) fragment.append(list);
    if (morphHints.length) {
      const hints = create('div', 'gloss-list morph-hints');
      for (const hint of morphHints) {
        const item = create('div', 'gloss-item');
        const rules = (hint.rules || []).map(rule => rule.title_ru || rule.explanation_ru || rule.tag).filter(Boolean);
        item.append(create('strong', '', hint.surface), create('span', '', rules.join(' · ') || (hint.tags || []).join(' ')));
        const explanations = (hint.rules || []).map(rule => rule.explanation_ru).filter(Boolean);
        if (explanations.length) item.title = explanations.join(' ');
        hints.append(item);
      }
      // Grammar is the noisiest hint: one click away instead of a grey block under every paragraph.
      const details = create('details', 'morph-hints-toggle');
      details.append(create('summary', '', `Грамматика · ${morphHints.length}`), hints);
      fragment.append(details);
    }
    return fragment;
  }
  let showingAdapted = false;
  let textView = 'adapted';
  const VIEW_OPTIONS = [['adapted', 'Упрощённый'], ['side', 'Рядом'], ['original', 'Оригинал']];
  const VIEW_TITLES = { adapted: 'Упрощённый текст', side: 'Оригинал и упрощённый рядом', original: 'Оригинальный текст' };
  const VIEW_HINTS = {
    adapted: 'На экране один текст — упрощённый. Нажмите на слово, чтобы увидеть перевод и разбор.',
    side: 'Слева оригинал, справа упрощённый вариант. Выделены слова, которые изменились.',
    original: 'Упрощённый вариант сохранён — его можно вернуть.'
  };
  function adaptationBar(mode) {
    const panel = $('adaptation-panel');
    const group = create('div', 'view-switch');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', 'Вид текста');
    for (const [value, label] of VIEW_OPTIONS) {
      const button = create('button', `view-switch-option${value === mode ? ' is-active' : ''}`, label);
      button.type = 'button';
      button.setAttribute('aria-pressed', String(value === mode));
      button.addEventListener('click', () => selectView(value));
      group.append(button);
    }
    panel.replaceChildren(create('span', 'eyebrow', VIEW_TITLES[mode]), group, create('small', '', VIEW_HINTS[mode]));
    panel.hidden = false;
  }
  function selectView(mode) {
    if (mode === 'original') { showOriginal(); return; }
    textView = mode;
    renderAdaptation(data.adaptation);
  }
  function showOriginal() {
    adaptationController?.abort();
    showingAdapted = false;
    adaptationRequested = false;
    textView = 'original';
    renderPage();
    if ((data.adaptation?.adaptation || data.adaptation)?.validated) adaptationBar('original');
  }
  function adaptedWords(target, text, startOffset) {
    // Same affordance as renderPage(): each word is a focusable, button-like span.
    let offset = startOffset ?? Number(target.dataset.start);
    for (const part of text.split(/(\p{L}[\p{L}\p{M}\u2019'-]*)/gu)) {
      if (!part) continue;
      const end = offset + cpLength(part);
      if (!/^\p{L}/u.test(part)) { target.append(document.createTextNode(part)); offset = end; continue; }
      const word = create('span', 'word', part);
      word.dataset.offset = String(offset);
      word.dataset.end = String(end);
      word.tabIndex = 0;
      word.setAttribute('role', 'button');
      word.setAttribute('aria-label', `${part}: перевод и разбор`);
      target.append(word);
      offset = end;
    }
    return offset;
  }
  // Paragraphs in the order the server produced them; offsets are code points into `source`.
  function textBlocks(source) {
    const text = String(source || '');
    const blocks = [];
    let utf16Cursor = 0;
    let offset = 0;
    for (const match of text.matchAll(/\S[\s\S]*?(?=\r?\n[ \t]*\r?\n|$)/g)) {
      offset += cpLength(text.slice(utf16Cursor, match.index));
      const body = match[0].trimEnd();
      blocks.push({ text: body, start: offset, end: offset + cpLength(body) });
      offset += cpLength(match[0]);
      utf16Cursor = match.index + match[0].length;
    }
    return blocks;
  }
  function hintsFor(adapted, block, seen) {
    const inside = item => Number(item.start) >= block.start && Number(item.start) < block.end;
    const content = glossNodes((adapted.glosses || []).filter(inside), (adapted.morph_hints || []).filter(inside), seen);
    if (!content.childNodes.length) return null;
    const notes = create('aside', 'paragraph-hints');
    notes.lang = 'ru';
    notes.setAttribute('aria-label', 'Подсказки к абзацу');
    notes.append(content);
    return notes;
  }
  function renderAdaptedText(adapted) {
    // One text on the screen: the simplified paragraphs replace the original ones instead of duplicating them.
    showingAdapted = true;
    textRoot.classList.remove('is-comparing');
    textRoot.replaceChildren();
    const seen = new Set();
    for (const [index, block] of textBlocks(adapted.text).entries()) {
      const p = create('p', 'adapted-paragraph');
      p.lang = 'tt';
      p.dataset.adapted = String(index);
      p.dataset.start = String(block.start);
      p.dataset.end = String(block.end);
      adaptedWords(p, block.text, block.start);
      textRoot.append(p);
      const notes = hintsFor(adapted, block, seen);
      if (notes) p.after(notes);
    }
  }
  const wordKey = part => part.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '');
  const splitTokens = text => String(text).split(/(\s+)/).filter(Boolean).map(part => ({ text: part, word: !/^\s+$/.test(part) }));
  // Word-level LCS: whatever falls outside the common subsequence is what the model changed.
  function diffWords(left, right) {
    const a = left.filter(token => token.word).map(token => wordKey(token.text));
    const b = right.filter(token => token.word).map(token => wordKey(token.text));
    const changedLeft = new Set();
    const changedRight = new Set();
    // A pathological paragraph is reported as changed rather than diffed word by word.
    if (a.length * b.length > 250000) return { changedLeft, changedRight, changed: a.join(' ') !== b.join(' ') };
    const dp = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
    for (let i = a.length - 1; i >= 0; i -= 1) {
      for (let j = b.length - 1; j >= 0; j -= 1) {
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < a.length && j < b.length) {
      if (a[i] === b[j]) { i += 1; j += 1; continue; }
      if (dp[i + 1][j] >= dp[i][j + 1]) { changedLeft.add(i); i += 1; }
      else { changedRight.add(j); j += 1; }
    }
    for (; i < a.length; i += 1) changedLeft.add(i);
    for (; j < b.length; j += 1) changedRight.add(j);
    return { changedLeft, changedRight, changed: changedLeft.size > 0 || changedRight.size > 0 };
  }
  function fillSource(target, tokens, changed) {
    let index = 0;
    for (const token of tokens) {
      if (!token.word) { target.append(document.createTextNode(token.text)); continue; }
      const position = index;
      index += 1;
      target.append(changed.has(position) ? create('span', 'diff-old', token.text) : document.createTextNode(token.text));
    }
  }
  function fillSimplified(target, tokens, changed, start) {
    let offset = start;
    let index = 0;
    for (const token of tokens) {
      if (!token.word) { target.append(document.createTextNode(token.text)); offset += cpLength(token.text); continue; }
      const position = index;
      index += 1;
      if (!changed.has(position)) { offset = adaptedWords(target, token.text, offset); continue; }
      const mark = create('span', 'diff-new');
      offset = adaptedWords(mark, token.text, offset);
      target.append(mark);
    }
  }
  function plural(count, one, few, many) {
    const hundreds = count % 100;
    const tens = count % 10;
    if (hundreds >= 11 && hundreds <= 14) return many;
    if (tens === 1) return one;
    if (tens >= 2 && tens <= 4) return few;
    return many;
  }
  function renderSideBySide(adapted) {
    // Paragraphs are paired by the server's own order, so one row holds one before/after pair.
    showingAdapted = true;
    textRoot.classList.add('is-comparing');
    textRoot.replaceChildren();
    const sources = textBlocks(adapted.original || pageText());
    const simplified = textBlocks(adapted.text);
    const rows = Math.max(sources.length, simplified.length);
    const grid = create('div', 'text-compare');
    const summary = create('p', 'compare-summary', '');
    grid.append(summary);
    const seen = new Set();
    let changedRows = 0;
    for (let index = 0; index < rows; index += 1) {
      const source = sources[index] || { text: '', start: 0, end: 0 };
      const target = simplified[index] || { text: '', start: 0, end: 0 };
      const sourceTokens = splitTokens(source.text);
      const targetTokens = splitTokens(target.text);
      const diff = diffWords(sourceTokens, targetTokens);
      if (diff.changed) changedRows += 1;
      const row = create('div', `compare-row${diff.changed ? '' : ' is-same'}`);
      const sourceCell = create('div', 'compare-cell compare-source');
      sourceCell.append(create('span', 'compare-label', 'Оригинал'));
      const sourceParagraph = create('p', '');
      sourceParagraph.lang = 'tt';
      fillSource(sourceParagraph, sourceTokens, diff.changedLeft);
      sourceCell.append(sourceParagraph);
      const simpleCell = create('div', 'compare-cell compare-simple');
      simpleCell.append(create('span', 'compare-label', diff.changed ? 'Проще' : 'Проще · без изменений'));
      const simpleParagraph = create('p', 'adapted-paragraph');
      simpleParagraph.lang = 'tt';
      simpleParagraph.dataset.adapted = String(index);
      simpleParagraph.dataset.start = String(target.start);
      simpleParagraph.dataset.end = String(target.end);
      fillSimplified(simpleParagraph, targetTokens, diff.changedRight, target.start);
      simpleCell.append(simpleParagraph);
      const notes = hintsFor(adapted, target, seen);
      if (notes) simpleCell.append(notes);
      row.append(sourceCell, simpleCell);
      grid.append(row);
    }
    summary.textContent = `Изменено ${changedRows} ${plural(changedRows, 'строка', 'строки', 'строк')} из ${rows}`;
    textRoot.append(grid);
  }
  function renderAdaptation(result) {
    hideMenu();
    closeDrawer();
    clearAdaptation();
    const adapted = result.adaptation || result;
    const rewritten = Boolean(adapted.text && adapted.text !== adapted.original && adapted.validated);
    if (rewritten && textView === 'original') textView = 'adapted';
    const side = rewritten && textView === 'side';
    if (rewritten) {
      if (side) renderSideBySide(adapted);
      else renderAdaptedText(adapted);
      adaptationBar(textView);
    } else {
      const glosses = adapted.glosses || [];
      const morphHints = adapted.morph_hints || [];
      const placed = new Set();
      for (const p of textRoot.querySelectorAll('p[data-paragraph]')) {
        const inside = within(p);
        const relevantGlosses = glosses.filter(inside);
        const relevantMorph = morphHints.filter(inside);
        [...relevantGlosses, ...relevantMorph].forEach(item => placed.add(item));
        // Load-time translations stay where they are; the adaptation adds only what is new.
        const { block, keys } = shownGlosses(p);
        const content = glossNodes(relevantGlosses, relevantMorph, keys);
        if (!content.childNodes.length) continue;
        const notes = create('aside', 'paragraph-hints');
        notes.lang = 'ru';
        notes.setAttribute('aria-label', 'Подсказки к абзацу');
        notes.append(content);
        (block || p).after(notes);
      }
      const leftoverGlosses = glosses.filter(gloss => !placed.has(gloss));
      const leftoverMorph = morphHints.filter(hint => !placed.has(hint));
      if (leftoverGlosses.length || leftoverMorph.length) {
        $('page-glosses').append(create('h3', '', 'Слова и формы рядом'), glossNodes(leftoverGlosses, leftoverMorph));
        $('page-glosses').hidden = false;
      }
    }
    $('reading-state').textContent = side ? 'Оригинал и упрощённый рядом' : adapted.validated ? 'Адаптированный текст' : 'Оригинал с подсказками';
    // The server knows why there is no rewrite (model off, a gate, a timeout); say that, not a platitude.
    showNotice(adapted.request_mode === 'targeted' ? 'Подсказки учитывают ваш комментарий.' :
      adapted.validated ? 'Более простой вариант помогает разобраться в исходном тексте.'
        : (adapted.message || 'Переводы уже под абзацами; грамматика раскрывается по кнопке «Грамматика».'));
    if (adapted.knobs) data.knobs = adapted.knobs;
  }
  async function adaptPage() {
    clearTimeout(adaptationTimer);
    if (pageLoading || $('adapt-page').disabled) return;
    adaptationRequested = true;
    if (data.adaptation) { renderAdaptation(data.adaptation); return; }
    const controller = new AbortController();
    adaptationController = controller;
    const epoch = pageEpoch;
    const requestOriginal = originalEpoch;
    await busy($('adapt-page'), 'Подбираем подсказки…', async () => {
      try {
        const result = await window.Kitap.streamAdaptation(`/api/pages/${docId}/${pageNo}/adapt/stream`, event => {
          if (epoch !== pageEpoch || requestOriginal !== originalEpoch) return;
          // Progress only: the rewrite is rendered once, when it is final, so nothing appears and then vanishes.
          if ((event.type === 'progress' || event.type === 'paragraph') && event.total) {
            showNotice(`Готовим более простой вариант: абзац ${Math.min(Number(event.paragraph) || 1, event.total)} из ${event.total}…`);
          }
        }, { signal: controller.signal });
        if (epoch === pageEpoch && requestOriginal === originalEpoch) { data.adaptation = result; renderAdaptation(result); }
      } catch (error) { if (!controller.signal.aborted && epoch === pageEpoch && requestOriginal === originalEpoch) showNotice(error.message); }
      finally { if (adaptationController === controller) adaptationController = null; }
    });
  }
  let pointerHeld = false;
  let gestureNotified = false;
  function selectionContext(start, end) {
    const source = pageText();
    const text = cpSlice(source, start, end);
    if (!text.trim() || end <= start) return null;
    const containing = paragraphs().filter(p => p.start < end && p.end > start);
    if (!containing.length) return null;
    if (containing.length > 1) {
      // One notice per gesture: a drag past the paragraph fires selectionchange many times over.
      if (!gestureNotified) { toast('Выделите фрагмент внутри одного абзаца.'); gestureNotified = true; }
      return null;
    }
    const sentences = containing.flatMap(p => p.sentences || []).filter(s => Number(s.start) < end && Number(s.end) > start);
    return {
      doc_id: docId, page_no: pageNo,
      selection: { start, end, text },
      sentence: sentences.length ? sentences.map(s => s.text).join(' ') : containing.map(p => p.text).join('\n\n'),
      paragraph: containing.map(p => p.text).join('\n\n')
    };
  }
  function adaptedBlockFor(node) {
    const element = node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement;
    return element?.closest('p[data-adapted]');
  }
  // Offsets always refer to the text actually displayed. The server resolves adaptation_id
  // to its own validated saved result and derives trusted context from that text.
  function adaptedSelectionContext(block, start, end) {
    const adapted = data.adaptation?.adaptation || data.adaptation;
    if (!block || !adapted?.text || end <= start) return null;
    const text = cpSlice(adapted.text, start, end);
    if (!text.trim()) return null;
    const adaptationId = data.adaptation?.adaptation_id || adapted.adaptation_id;
    if (!adaptationId) return { unmapped: true, selection: { start, end, text } };
    const paragraph = block.textContent;
    const blockStart = Number(block.dataset.start);
    const sentences = Array.from(paragraph.matchAll(/[^.!?…]+(?:[.!?…]+["»”']*|$)/g))
      .filter(match => blockStart + cpLength(paragraph.slice(0, match.index + match[0].length)) > start
        && blockStart + cpLength(paragraph.slice(0, match.index)) < end)
      .map(match => match[0].trim());
    return {
      doc_id: docId, page_no: pageNo,
      adaptation_id: Number(adaptationId),
      selection: { start, end, text },
      sentence: sentences.join(' ') || paragraph,
      paragraph
    };
  }
  function paragraphFor(node) {
    const element = node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement;
    return element?.closest('p[data-paragraph]');
  }
  function offsetInParagraph(paragraph, node, offset) {
    const range = document.createRange();
    range.selectNodeContents(paragraph);
    range.setEnd(node, offset);
    return Number(paragraph.dataset.start) + cpLength(range.toString());
  }
  function placeMenu(anchor, keyboard = false) {
    menuAnchor = anchor;
    const rect = anchor.getBoundingClientRect();
    menu.hidden = false;
    const width = menu.offsetWidth;
    const height = menu.offsetHeight;
    const viewport = window.visualViewport;
    const x = viewport?.offsetLeft || 0;
    const y = viewport?.offsetTop || 0;
    const viewportWidth = viewport?.width || innerWidth;
    const viewportHeight = viewport?.height || innerHeight;
    const left = Math.max(x + 8, Math.min(x + viewportWidth - width - 8, rect.left + rect.width / 2 - width / 2));
    const preferredTop = rect.top - height - 10 < y + 8 ? rect.bottom + 10 : rect.top - height - 10;
    const top = Math.max(y + 8, Math.min(y + viewportHeight - height - 8, preferredTop));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
    if (keyboard) menu.querySelector('button').focus({ preventScroll: true });
  }
  function captureSelection() {
    // While the button is held the selection is still moving: placing the menu now makes it jump
    // around and vanish as the pointer leaves the text. It is placed once, on release.
    if (pointerHeld || pageLoading) return;
    const selected = window.getSelection();
    if (!selected || selected.isCollapsed || !selected.rangeCount) {
      if (menuAnchor instanceof Range) hideMenu();
      return;
    }
    const range = selected.getRangeAt(0);
    if (showingAdapted) {
      const startBlock = adaptedBlockFor(range.startContainer);
      const endBlock = adaptedBlockFor(range.endContainer);
      if (!startBlock || !endBlock || !textRoot.contains(startBlock) || !textRoot.contains(endBlock)) return hideMenu();
      if (startBlock !== endBlock) {
        if (!gestureNotified) { toast('Выделите фрагмент внутри одного абзаца.'); gestureNotified = true; }
        return hideMenu();
      }
      activeSelection = adaptedSelectionContext(startBlock,
        offsetInParagraph(startBlock, range.startContainer, range.startOffset),
        offsetInParagraph(endBlock, range.endContainer, range.endOffset));
      if (activeSelection) placeMenu(range.cloneRange());
      else hideMenu();
      return;
    }
    const startParagraph = paragraphFor(range.startContainer);
    const endParagraph = paragraphFor(range.endContainer);
    if (!startParagraph || !endParagraph || !textRoot.contains(startParagraph) || !textRoot.contains(endParagraph)) return hideMenu();
    const start = offsetInParagraph(startParagraph, range.startContainer, range.startOffset);
    const end = offsetInParagraph(endParagraph, range.endContainer, range.endOffset);
    activeSelection = selectionContext(start, end);
    if (activeSelection) placeMenu(range.cloneRange());
    else hideMenu();
  }
  textRoot.addEventListener('click', event => {
    if (pageLoading) return;
    const selected = window.getSelection();
    if (selected && !selected.isCollapsed) return;
    const word = event.target.closest('.word');
    if (!word) return hideMenu();
    activeSelection = showingAdapted ? adaptedSelectionContext(adaptedBlockFor(word), Number(word.dataset.offset), Number(word.dataset.end))
      : selectionContext(Number(word.dataset.offset), Number(word.dataset.end));
    if (activeSelection) placeMenu(word);
  });
  textRoot.addEventListener('keydown', event => {
    if (pageLoading) return;
    if ((event.key !== 'Enter' && event.key !== ' ') || !event.target.matches('.word')) return;
    event.preventDefault();
    activeSelection = showingAdapted ? adaptedSelectionContext(adaptedBlockFor(event.target), Number(event.target.dataset.offset), Number(event.target.dataset.end))
      : selectionContext(Number(event.target.dataset.offset), Number(event.target.dataset.end));
    if (activeSelection) placeMenu(event.target, true);
  });
  document.addEventListener('selectionchange', () => {
    clearTimeout(selectionTimer);
    selectionTimer = setTimeout(captureSelection, 130);
  });
  document.addEventListener('pointerdown', event => {
    pointerHeld = true;
    gestureNotified = false;
    if (!menu.contains(event.target)) hideMenu();
  });
  document.addEventListener('pointerup', event => {
    pointerHeld = false;
    clearTimeout(selectionTimer);
    if (menu.contains(event.target) || drawer.contains(event.target)) return;
    selectionTimer = setTimeout(captureSelection, 50);
  });
  document.addEventListener('pointercancel', () => { pointerHeld = false; });
  menu.addEventListener('pointerdown', event => event.preventDefault());
  menu.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const buttons = Array.from(menu.querySelectorAll('button'));
    const index = buttons.indexOf(document.activeElement);
    buttons[(index + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length].focus();
  });

  function renderTranslation(result, body) {
    const word = result.word || {};
    const translation = typeof word === 'string' ? word : word.translation || word.translation_ru;
    if (translation) body.append(create('p', 'translation-primary', translation));
    if (word.lemma) body.append(create('p', 'translation-lemma', `Начальная форма: ${word.lemma}${word.level ? ` · ${['A1','A2','B1','B2','C1','C2'][Math.min(5, Math.max(0, word.level - 1))]}` : ''}`));
    if (word.lemma && word.lemma.includes(' ')) body.append(create('p', 'translation-note', 'Устойчивое выражение: переводится целиком, а не по словам.'));
    if (result.sentence_ru) body.append(create('p', 'translation-context', result.sentence_ru));
    if (result.translation && !translation) body.append(create('p', 'translation-primary', result.translation));
    if (result.note) body.append(create('p', 'translation-note', result.note));
    if (!translation && !result.sentence_ru && !result.translation && !result.note) body.append(create('p', 'translation-note', 'Для этого фрагмента пока нет словарного перевода. Попробуйте выбрать отдельное слово.'));
    if (result.words?.length) body.append(glossNodes(result.words));
  }
  function renderMorph(result, body) {
    const tokens = result.tokens || (result.surface ? [result] : []);
    if (!tokens.length) body.append(create('p', 'drawer-caption', 'Разбор для этого фрагмента не найден. Попробуйте выбрать отдельное слово.'));
    for (const token of tokens) {
      const entry = create('div', 'morph-entry');
      const heading = create('h3', 'morph-heading', token.surface);
      entry.append(heading);
      if (!token.unknown && token.lemma) {
        const lemma = create('p', 'morph-lemma');
        lemma.append(create('span', 'morph-lemma-label', 'Лемма: '), create('strong', '', token.lemma));
        if (token.lemma_ru) lemma.append(document.createTextNode(` — ${token.lemma_ru}`));
        entry.append(lemma);
      }
      if (token.unknown) entry.append(create('p', 'drawer-caption', 'Для этой формы нет надёжного разбора в словаре.'));
      const parts = create('div', 'morph-parts');
      for (const part of token.breakdown || []) {
        if (part.kind === 'lemma') continue;
        const item = create('div', 'morph-part');
        if (part.part) item.append(create('strong', '', part.part));
        item.append(create('b', '', part.title || part.role || 'Грамматическая помета'));
        if (part.note) item.append(create('p', '', part.note));
        if (part.example) item.append(create('small', '', part.example));
        parts.append(item);
      }
      entry.append(parts);
      if (token.gloss_ru) entry.append(create('p', 'translation-note', token.gloss_ru));
      body.append(entry);
    }
    if (result.note) body.append(create('p', 'drawer-caption', result.note));
  }
  function renderSelectionAdaptation(result, body) {
    const adapted = result.adaptation || result;
    // The drawer already echoes the chosen fragment; a rewrite replaces that echo instead of doubling it.
    const echo = body.querySelector('.drawer-selected');
    const original = String(adapted.original ?? echo?.textContent ?? '');
    const text = String(adapted.text ?? '');
    const rewritten = Boolean(text.trim()) && text.trim() !== original.trim();
    if (!rewritten) echo?.classList.add('is-plain');
    else if (echo) echo.textContent = text;
    else body.append(create('p', 'drawer-selected', text));
    if (rewritten && original.trim()) {
      const was = create('div', 'drawer-original');
      was.append(create('span', 'drawer-original-label', 'Было'), create('p', '', original));
      body.append(was);
    }
    body.append(glossNodes(adapted.glosses, adapted.morph_hints));
    const reasons = {
      busy: 'Модель сейчас занята. Повторите упрощение через несколько секунд.',
      context_limit: 'Для этого запроса слишком много текста. Выделите более короткий фрагмент.',
      incomplete: 'Модель не завершила упрощение. Исходный фрагмент сохранён.',
      unavailable: 'Модель недоступна. Показан исходный фрагмент с подсказками.'
    };
    const message = adapted.message || reasons[adapted.reason_code] || (adapted.validated
      ? 'Более простой вариант с сохранением смысла.' : 'Исходный фрагмент с подсказками к словам и формам.');
    const status = create('p', 'drawer-caption adaptation-status', message);
    status.setAttribute('role', 'status');
    if (adapted.reason_code) status.dataset.reason = adapted.reason_code;
    body.append(status);
    if (adapted.request_mode === 'targeted') body.append(create('p', 'drawer-caption', 'Подсказки подобраны с учётом вашего комментария.'));
    const explanation = result.comment_explanation || adapted.comment_explanation;
    if (explanation) body.append(create('p', 'drawer-comment-explanation', explanation));
  }
  function originalOnlyDrawer(selected) {
    openDrawer('Разбор на оригинале', selected);
    $('drawer-content').append(create('p', 'drawer-caption', 'Разбор и перевод работают на оригинальном тексте.'));
    const button = create('button', 'btn btn-outline small-btn', 'Показать оригинал');
    button.type = 'button';
    button.addEventListener('click', showOriginal);
    $('drawer-content').append(button);
  }
  async function selectionAction(action, comment = '', selection = activeSelection) {
    if (!selection || pageLoading) return;
    if (selection.unmapped) { originalOnlyDrawer(selection.selection.text); return; }
    if (action === 'comment' && !comment) {
      openDrawer('Что именно непонятно?', selection.selection.text);
      const form = create('form', 'comment-form');
      const label = create('label', '', 'Например: «Не понимаю, что означает этот суффикс»');
      label.htmlFor = 'selection-comment';
      const field = create('textarea', 'form-control');
      field.id = 'selection-comment'; field.rows = 2; field.maxLength = 1000; field.required = true;
      const submit = create('button', 'btn btn-accent', 'Помочь с этим фрагментом ↗');
      submit.type = 'submit';
      form.append(label, field, submit);
      form.addEventListener('submit', event => { event.preventDefault(); if (field.value.trim()) selectionAction('comment', field.value.trim(), selection); });
      $('drawer-content').append(form);
      field.focus({ preventScroll: true });
      return;
    }
    const title = { translate: 'Перевод', morph: 'Как устроено слово', simplify: 'Чуть понятнее', comment: 'Разбираемся в вашем вопросе' }[action];
    const epoch = openDrawer(title, selection.selection.text);
    const controller = new AbortController();
    selectionController = controller;
    const loading = loadingDrawer();
    try {
      const { unmapped, ...payload } = selection;
      const result = await api('/api/selection', { method: 'POST', body: { ...payload, action, comment }, signal: controller.signal });
      if (epoch !== drawerEpoch) return;
      loading.remove();
      if (result.hints_lowered) toast('Эта страница даётся непросто — подсказки на ней станут подробнее.');
      if (action === 'translate') renderTranslation(result, $('drawer-content'));
      else if (action === 'morph') renderMorph(result, $('drawer-content'));
      else renderSelectionAdaptation(result, $('drawer-content'));
    } catch (error) {
      if (epoch !== drawerEpoch || controller.signal.aborted) return;
      loading.remove();
      $('drawer-content').append(create('p', 'form-error', error.message));
      const retry = create('button', 'btn btn-outline small-btn', 'Попробовать ещё раз');
      retry.type = 'button';
      retry.addEventListener('click', () => selectionAction(action, comment, selection));
      $('drawer-content').append(retry);
    } finally {
      if (selectionController === controller) selectionController = null;
    }
  }
  menu.querySelectorAll('[data-selection-action]').forEach(button => button.addEventListener('click', () => selectionAction(button.dataset.selectionAction)));
  $('close-drawer').addEventListener('click', closeDrawer);
  $('adapt-page').addEventListener('click', adaptPage);
  $('restore-original').addEventListener('click', () => {
    clearTimeout(adaptationTimer);
    showOriginal();
    toast('Вы читаете оригинальный текст.');
  });

  async function loadPage(number) {
    if (pageLoading || !Number.isInteger(number) || number < 1 || number > pageCount || number === pageNo) return;
    pageLoading = true;
    pageEpoch += 1;
    quizViewEpoch += 1;
    adaptationRequested = false;
    clearTimeout(adaptationTimer);
    adaptationController?.abort();
    $('next-page').disabled = true;
    $('next-page-direct').disabled = true;
    $('previous-page').disabled = true;
    $('page-jump-form').querySelector('button').disabled = true;
    textRoot.setAttribute('aria-busy', 'true');
    closeDrawer();
    hideMenu();
    showNotice(`Открываем страницу ${number}…`);
    try {
      const next = await api(`/api/pages/${docId}/${number}`);
      data = next;
      pageNo = Number(next.page_no) || number;
      pageCount = Number(next.page_count || next.document?.page_count) || pageCount;
      quiz = { questions: [], index: 0, results: [], done: false, pending: false };
      preparedQuiz = null;
      waitingForQuiz = false;
      renderPage();
      prepareQuiz();
      history.pushState({ page: pageNo }, '', `/read/${docId}?page=${pageNo}`);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (error) { showNotice(error.message); prepareQuiz(); }
    finally {
      pageLoading = false;
      $('next-page').disabled = false;
      $('next-page-direct').disabled = false;
      $('previous-page').disabled = pageNo <= 1;
      $('page-jump-form').querySelector('button').disabled = false;
      textRoot.removeAttribute('aria-busy');
      $('page-jump').value = pageNo;
    }
  }
  function nextDestination() {
    waitingForQuiz = false;
    $('quiz-dialog').close();
    if (pageNo >= pageCount) { window.location.assign('/profile'); return; }
    loadPage(pageNo + 1);
  }
  function quizButton(label, className, callback) {
    const button = create('button', `btn ${className}`, label);
    button.type = 'button';
    button.addEventListener('click', callback);
    return button;
  }
  function resetQuizScreen(title, eyebrow) {
    $('quiz-title').textContent = title;
    $('quiz-eyebrow').textContent = eyebrow;
    $('quiz-content').replaceChildren();
    $('quiz-footer').replaceChildren();
  }
  function openQuiz() {
    if (pageLoading) return;
    if (data.quiz_completed) return nextDestination();
    if (quiz.done) return showQuizSummary();
    quizViewEpoch += 1;
    waitingForQuiz = false;
    closeDrawer();
    hideMenu();
    resetQuizScreen('Проверим понимание?', 'Маленькая пауза');
    $('quiz-content').append(create('p', 'quiz-intro', 'Несколько коротких вопросов помогут понять, какие подсказки пригодятся дальше. Это самопроверка — здесь можно ошибаться.'), create('p', 'quiz-intro-note', 'Вы можете пропустить вопросы и продолжить чтение.'));
    $('quiz-footer').append(quizButton('Пропустить', 'btn-text', nextDestination), quizButton('Попробовать ↗', 'btn-accent', startQuiz));
    if (!$('quiz-dialog').open) $('quiz-dialog').showModal();
  }
  async function startQuiz(event) {
    const button = event.currentTarget;
    const epoch = pageEpoch;
    const view = quizViewEpoch;
    await busy(button, 'Открываем…', async () => {
      try {
        const result = preparedQuiz && !['preparing', 'deferred'].includes(preparedQuiz.status)
          ? preparedQuiz : await api(`/api/quiz/${docId}/${pageNo}`, { timeout: 10000 });
        if (epoch !== pageEpoch || view !== quizViewEpoch || !$('quiz-dialog').open) return;
        openPreparedQuiz(result);
      } catch (error) {
        if (epoch !== pageEpoch || view !== quizViewEpoch || !$('quiz-dialog').open) return;
        const previous = $('quiz-content').querySelector('.form-error');
        if (previous) previous.remove();
        $('quiz-content').append(create('p', 'form-error', error.message));
      }
    });
  }
  function openPreparedQuiz(result) {
    quiz.questions = result.questions || [];
    waitingForQuiz = !quiz.questions.length && ['preparing', 'deferred'].includes(result.status);
    if (!quiz.questions.length) {
      resetQuizScreen(waitingForQuiz ? 'Вопросы ещё готовятся' : 'Продолжим историю', 'Самопроверка');
      $('quiz-content').append(create('p', 'quiz-intro', waitingForQuiz
        ? 'Можно пока вернуться к тексту. Готовые вопросы появятся здесь автоматически.'
        : 'Для этой страницы пока нет вопросов. Можно продолжить чтение с текущими подсказками.'));
      $('quiz-footer').append(quizButton('Вернуться к тексту', 'btn-text', () => $('quiz-dialog').close()),
        quizButton(pageNo >= pageCount ? 'К моему прогрессу ↗' : 'Читать дальше →', 'btn-accent', nextDestination));
      return;
    }
    waitingForQuiz = false;
    quiz.index = Math.min(quiz.index, quiz.questions.length - 1);
    showQuestion();
  }
  function prepareQuiz() {
    clearTimeout(quizPreparationTimer);
    const epoch = pageEpoch;
    const number = pageNo;
    let attempts = 0;
    const poll = async () => {
      if (epoch !== pageEpoch) return;
      attempts += 1;
      try {
        const result = await api(`/api/quiz/${docId}/${number}`, { timeout: 10000 });
        if (epoch !== pageEpoch) return;
        preparedQuiz = result;
        if (waitingForQuiz && $('quiz-dialog').open) openPreparedQuiz(result);
        if (!['preparing', 'deferred'].includes(result.status)) return;
      } catch { /* Preparation never interrupts reading; opening the quiz can retry. */ }
      if (epoch === pageEpoch && attempts < 90) quizPreparationTimer = setTimeout(poll, 2000);
    };
    poll();
  }
  function showQuestion() {
    const question = quiz.questions[quiz.index];
    const axisLabels = { concrete: 'Лексика и детали', gist: 'Общий смысл', grammar: 'Грамматика' };
    resetQuizScreen(question.prompt, `${quiz.index + 1} / ${quiz.questions.length} · ${axisLabels[question.axis] || 'Понимание'}`);
    $('quiz-title').lang = 'ru';
    const options = create('div', 'quiz-options');
    options.lang = 'ru';
    for (const option of question.options || []) {
      const button = create('button', 'quiz-option', option.text);
      button.type = 'button'; button.dataset.option = option.id;
      button.addEventListener('click', () => answerQuestion(question, option.id, options));
      options.append(button);
    }
    $('quiz-content').append(options);
    $('quiz-footer').append(quizButton('Пропустить самопроверку', 'btn-text', () => { if (!quiz.pending) nextDestination(); }));
    if (quiz.results[quiz.index]) displayVerdict(quiz.results[quiz.index], options);
  }
  function displayVerdict(result, options) {
    for (const option of options.querySelectorAll('button')) {
      option.disabled = true;
      if (String(option.dataset.option) === String(result.correct_id)) option.classList.add('correct');
      else if (String(option.dataset.option) === String(result.chosen_id)) option.classList.add('incorrect');
    }
    const verdict = create('div', `quiz-verdict${result.correct ? '' : ' incorrect'}`);
    verdict.setAttribute('role', 'status');
    verdict.append(create('strong', '', result.correct ? 'Верно. Так держать!' : 'Почти. Разберёмся вместе.'), create('p', '', result.explanation || (result.correct ? 'Вы правильно поняли этот фрагмент.' : 'Посмотрите на отмеченный правильный вариант.')));
    $('quiz-content').append(verdict);
    $('quiz-footer').replaceChildren(quizButton(quiz.index + 1 >= quiz.questions.length ? 'Посмотреть результат →' : 'Следующий вопрос →', 'btn-accent', () => {
      quiz.index += 1;
      if (quiz.index >= quiz.questions.length) { quiz.done = true; showQuizSummary(); }
      else showQuestion();
    }));
  }
  async function answerQuestion(question, chosenId, options) {
    if (quiz.pending) return;
    quiz.pending = true;
    const requestPage = pageEpoch;
    const answeringQuiz = quiz;
    const view = quizViewEpoch;
    const index = quiz.index;
    options.querySelectorAll('button').forEach(button => { button.disabled = true; });
    $('quiz-footer').querySelectorAll('button').forEach(button => { button.disabled = true; });
    try {
      const result = await api('/api/quiz/answer', { method: 'POST', body: { question_id: question.id, chosen_id: chosenId } });
      if (requestPage !== pageEpoch) return;
      result.chosen_id = result.chosen_id ?? chosenId;
      result.axis = question.axis;
      quiz.results[index] = result;
      if (result.state) { data.state = result.state; updateScores(result.state); }
      if (result.knobs) data.knobs = result.knobs;
      if (view === quizViewEpoch && options.isConnected && $('quiz-dialog').open) displayVerdict(result, options);
    } catch (error) {
      if (requestPage !== pageEpoch) return;
      toast(error.message);
      options.querySelectorAll('button').forEach(button => { button.disabled = false; });
      $('quiz-footer').querySelectorAll('button').forEach(button => { button.disabled = false; });
    } finally { answeringQuiz.pending = false; }
  }
  function showQuizSummary() {
    resetQuizScreen('Ещё одна страница понятнее', 'Отличный шаг вперёд');
    $('quiz-title').lang = 'ru';
    const results = create('div', 'quiz-results');
    for (const [axis, title] of [['concrete', 'Лексика'], ['gist', 'Смысл'], ['grammar', 'Грамматика']]) {
      const answers = quiz.results.filter(item => item.axis === axis);
      const item = create('div');
      item.append(create('strong', '', !answers.length ? '—' : answers.every(answer => answer.correct) ? '✓' : '↗'), create('span', '', title));
      results.append(item);
    }
    const state = data.state || {};
    const weakest = ['concrete', 'gist', 'grammar'].sort((a, b) => Number(state[`rate_${a}`] ?? .5) - Number(state[`rate_${b}`] ?? .5))[0];
    const guidance = { concrete: 'Дальше будет больше подсказок к сложным словам.', gist: 'Дальше поможем разобраться в длинных предложениях.', grammar: 'Дальше будет больше подсказок к формам слов и аффиксам.' }[weakest];
    $('quiz-content').append(results, create('p', 'quiz-summary-note', pageNo >= pageCount ? 'История прочитана. Вы можете увидеть свой прогресс и выбрать следующую.' : guidance));
    $('quiz-footer').append(quizButton('Вернуться к тексту', 'btn-text', () => $('quiz-dialog').close()), quizButton(pageNo >= pageCount ? 'Мой прогресс ↗' : 'Читать дальше →', 'btn-accent', nextDestination));
    if (!$('quiz-dialog').open) $('quiz-dialog').showModal();
  }
  $('quiz-close').addEventListener('click', () => $('quiz-dialog').close());
  $('quiz-dialog').addEventListener('close', () => { waitingForQuiz = false; quizViewEpoch += 1; });
  $('next-page').addEventListener('click', openQuiz);
  $('next-page-direct').addEventListener('click', () => { if (!pageLoading) nextDestination(); });
  $('previous-page').addEventListener('click', () => loadPage(pageNo - 1));
  // The "N из M" counter in the top line is the place readers expect to type a page number.
  $('page-number').addEventListener('click', () => { $('page-jump').focus(); $('page-jump').select(); });
  $('page-jump-form').addEventListener('submit', event => {
    event.preventDefault();
    if (event.target.reportValidity()) loadPage(Number($('page-jump').value));
  });
  $('font-increase').addEventListener('click', () => changeFont(1));
  $('font-decrease').addEventListener('click', () => changeFont(-1));
  function changeFont(delta) {
    fontSize = Math.max(17, Math.min(29, fontSize + delta));
    textRoot.style.setProperty('--reader-size', `${fontSize}px`);
    try { localStorage.setItem('kitapbu-font-size', fontSize); } catch { /* Font adjustment still works without storage. */ }
    toast(`Размер текста: ${fontSize}`);
  }
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') { hideMenu(); closeDrawer(); }
    const target = event.target;
    if (target.matches('input,textarea,button,a,[contenteditable=true]') || document.querySelector('dialog[open]')) return;
    if (event.altKey && event.key === 'ArrowRight') { event.preventDefault(); openQuiz(); }
    if (event.altKey && event.key === 'ArrowLeft') { event.preventDefault(); loadPage(pageNo - 1); }
  });
  window.addEventListener('popstate', () => { window.location.reload(); });
  const repositionMenu = () => { if (!menu.hidden && menuAnchor) placeMenu(menuAnchor); };
  window.addEventListener('resize', repositionMenu);
  window.addEventListener('scroll', repositionMenu, { passive: true });
  window.visualViewport?.addEventListener('resize', repositionMenu);
  window.visualViewport?.addEventListener('scroll', repositionMenu);
  renderPage();
  prepareQuiz();
})();
