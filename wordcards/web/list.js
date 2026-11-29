(() => {
  'use strict';

  const { api, qs, flash } = window.WC;
  const key = qs('key');
  const flashEl = document.getElementById('flash');
  const titleEl = document.getElementById('title');
  const subEl = document.getElementById('sub');
  const content = document.getElementById('content');
  const grid = document.getElementById('unit-grid');
  const unitInput = document.getElementById('unit-size');
  const slot = document.getElementById('resume-slot');
  const emptyHint = document.getElementById('empty-hint');
  const rangeForm = document.getElementById('range-form');
  const rangeList = document.getElementById('range-list');
  const rangeFrom = document.getElementById('range-from');
  const rangeTo = document.getElementById('range-to');
  const rangeBtn = document.getElementById('range-btn');
  const deleteBtn = document.getElementById('delete-btn');

  const unitKey = `wordcards.unit.${key}`;
  const posKey = `wordcards.pos.${key}`;

  let name = '';
  let count = 0;
  let unit = 50;

  init();

  function init() {
    if (!key) {
      fail('缺少词库标识');
      return;
    }
    if (qs('msg')) flash(flashEl, qs('msg'), 'ok');
    if (qs('err')) flash(flashEl, qs('err'), 'err');

    rangeForm.addEventListener('submit', (event) => {
      const from = Number(rangeFrom.value);
      const to = Number(rangeTo.value);
      if (!Number.isFinite(from) || !Number.isFinite(to) || to < from) {
        event.preventDefault();
        flash(flashEl, '结束序号不能小于开始序号', 'err');
      }
    });
    unitInput.addEventListener('change', () => {
      unit = clampUnit(unitInput.value);
      unitInput.value = unit;
      try {
        localStorage.setItem(unitKey, String(unit));
      } catch (_) {}
      renderUnits();
    });
    deleteBtn.addEventListener('click', onDelete);

    load();
  }

  async function load() {
    try {
      const info = await api(`api/lists/${key}`);
      name = info.name || '';
      count = Number(info.count) || 0;
      titleEl.textContent = name;
      subEl.textContent = `${count} 个词`;
      document.title = `${name} · 单词卡`;
      content.hidden = false;

      rangeList.value = key;
      rangeFrom.max = String(Math.max(1, count));
      rangeTo.max = String(Math.max(1, count));
      rangeFrom.value = '1';
      rangeTo.value = String(Math.max(1, count));
      rangeBtn.disabled = count < 1;

      unit = readUnit();
      unitInput.value = unit;
      renderUnits();
      renderResume();
    } catch (err) {
      fail(err.message);
    }
  }

  function fail(message) {
    titleEl.textContent = '词库不存在';
    flash(flashEl, message, 'err');
    content.hidden = true;
  }

  function readUnit() {
    try {
      return clampUnit(localStorage.getItem(unitKey) || 50);
    } catch (_) {
      return 50;
    }
  }

  function clampUnit(value) {
    const n = Math.round(Number(value));
    if (!Number.isFinite(n)) return 50;
    return Math.min(500, Math.max(5, n));
  }

  function studyURL(from, to, at) {
    let url = `study.html?key=${key}&from=${from}&to=${to}`;
    if (at) url += `&at=${at}`;
    return url;
  }

  function renderUnits() {
    grid.replaceChildren();
    if (count < 1) {
      emptyHint.hidden = false;
      return;
    }
    emptyHint.hidden = true;

    const frag = document.createDocumentFragment();
    let i = 0;
    for (let from = 1; from <= count; from += unit) {
      const to = Math.min(count, from + unit - 1);
      i++;
      const a = document.createElement('a');
      a.className = 'unit';
      a.href = studyURL(from, to);

      const no = document.createElement('span');
      no.className = 'unit-no';
      no.textContent = `U${i}`;

      const range = document.createElement('span');
      range.className = 'unit-range';
      range.textContent = `${from}–${to}`;

      a.append(no, range);
      frag.appendChild(a);
    }
    grid.appendChild(frag);
  }

  function renderResume() {
    slot.replaceChildren();
    let pos = null;
    try {
      pos = JSON.parse(localStorage.getItem(posKey) || 'null');
    } catch (_) {
      pos = null;
    }
    if (!pos || !validPos(pos)) return;

    const len = pos.to - pos.from + 1;
    const done = pos.cursor >= len;
    const a = document.createElement('a');
    a.className = 'resume';
    a.href = `${studyURL(pos.from, pos.to, done ? 0 : pos.cursor)}&mode=${pos.mode === 'auto' ? 'auto' : 'manual'}`;

    const label = document.createElement('span');
    label.className = 'resume-label';
    label.textContent = done ? '上次已过完' : '继续上次';

    const meta = document.createElement('span');
    meta.className = 'resume-meta';
    meta.textContent = done
      ? `第 ${pos.from}–${pos.to} 个`
      : `第 ${pos.from}–${pos.to} 个 · 停在第 ${pos.from + pos.cursor} 个`;

    a.append(label, meta);
    slot.appendChild(a);
  }

  function validPos(pos) {
    return (
      Number.isInteger(pos.from) &&
      Number.isInteger(pos.to) &&
      Number.isInteger(pos.cursor) &&
      pos.from >= 1 &&
      pos.to <= count &&
      pos.from <= pos.to &&
      pos.cursor >= 0
    );
  }

  async function onDelete() {
    if (!window.confirm(`删除词库「${name}」及其全部单词？此操作不可恢复。`)) return;
    deleteBtn.disabled = true;
    try {
      await api(`api/lists/${key}`, { method: 'DELETE' });
      try {
        localStorage.removeItem(unitKey);
        localStorage.removeItem(posKey);
      } catch (_) {}
      window.location.href = `./?msg=${encodeURIComponent('词库已删除')}`;
    } catch (err) {
      deleteBtn.disabled = false;
      flash(flashEl, err.message, 'err');
    }
  }
})();
