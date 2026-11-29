(() => {
  'use strict';

  const { api, qs } = window.WC;
  const key = qs('key');
  const from = Number(qs('from')) || 1;
  const to = Number(qs('to')) || 0;
  const startAt = Number(qs('at')) || 0;
  const initialMode = qs('mode') === 'auto' ? 'auto' : 'manual';
  const posKey = `wordcards.pos.${key}`;
  let listName = '';

  const el = {
    card: document.getElementById('card'),
    stage: document.getElementById('stage'),
    front: document.getElementById('front'),
    back: document.getElementById('back'),
    hint: document.getElementById('hint'),
    counter: document.getElementById('counter'),
    fill: document.getElementById('fill'),
    speed: document.getElementById('speed'),
    secX: document.getElementById('sec-x'),
    secY: document.getElementById('sec-y'),
    pause: document.getElementById('pause'),
    prev: document.getElementById('prev'),
    again: document.getElementById('again'),
    done: document.getElementById('done'),
    doneMeta: document.getElementById('done-meta'),
    backLink: document.getElementById('back-link'),
    doneBack: document.getElementById('done-back'),
    footHint: document.getElementById('foot-hint'),
    modeButtons: Array.from(document.querySelectorAll('.mode-switch button')),
  };

  let words = [];
  let index = startAt;
  let phase = 'front';
  let mode = initialMode;
  let x = readSec('wordcards.x', 3);
  let y = readSec('wordcards.y', 2);
  let finished = false;
  let paused = false;
  let timerId = 0;
  let rafId = 0;
  let phaseStart = 0;
  let phaseDur = 0;
  let pausedRemain = 0;
  let lastTap = 0;
  let rangeFrom = from;
  let rangeTo = to;

  init();

  async function init() {
    bind();
    el.secX.value = x;
    el.secY.value = y;
    syncModeUI();

    if (key) {
      const back = `list.html?key=${key}`;
      el.backLink.href = back;
      el.doneBack.href = back;
    }

    if (!key) {
      showError('缺少词库标识');
      return;
    }

    try {
      const url = `api/words?key=${key}&from=${from}&to=${to}`;
      const data = await api(url);
      if (data.list && data.list.name) {
        listName = data.list.name;
        document.title = `${listName} · 学习`;
      }
      words = Array.isArray(data.words) ? data.words : [];
      if (Number.isFinite(data.from)) rangeFrom = data.from;
      if (Number.isFinite(data.to)) rangeTo = data.to;
    } catch (err) {
      showError(err.message);
      return;
    }

    if (index < 0 || index > words.length - 1) index = 0;
    if (!words.length) {
      finish();
      return;
    }
    render();
    if (mode === 'auto') startPhase();
    saveProgress(false);
  }

  function bind() {
    el.stage.addEventListener('click', onStageClick);
    el.prev.addEventListener('click', prev);
    el.pause.addEventListener('click', togglePause);
    el.again.addEventListener('click', restart);
    el.modeButtons.forEach((button) => {
      button.addEventListener('click', () => setMode(button.dataset.mode));
    });
    el.secX.addEventListener('change', () => {
      x = clampSec(el.secX.value, 3);
      el.secX.value = x;
      try {
        localStorage.setItem('wordcards.x', String(x));
      } catch (_) {}
      if (mode === 'auto' && !paused && !finished) startPhase();
    });
    el.secY.addEventListener('change', () => {
      y = clampSec(el.secY.value, 2);
      el.secY.value = y;
      try {
        localStorage.setItem('wordcards.y', String(y));
      } catch (_) {}
      if (mode === 'auto' && !paused && !finished) startPhase();
    });
    document.addEventListener('keydown', onKey);
    document.addEventListener('visibilitychange', () => {
      if (document.hidden && mode === 'auto' && !paused && !finished) togglePause();
    });
    window.addEventListener('pagehide', () => saveProgress(finished));
  }

  function onStageClick(event) {
    if (event.target.closest('button, a, input, label, select')) return;
    if (finished) return;
    if (mode === 'auto') {
      togglePause();
      return;
    }
    const now = performance.now();
    if (now - lastTap < 180) return;
    lastTap = now;
    next();
  }

  function onKey(event) {
    if (event.target.matches('input, textarea, select')) return;
    if (event.key === ' ' || event.key === 'Enter') {
      event.preventDefault();
      if (mode === 'auto') togglePause();
      else next();
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      next();
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault();
      prev();
    }
  }

  function next() {
    if (finished) return;
    if (mode === 'auto' && paused) return;

    if (phase === 'front') {
      phase = 'back';
      render();
      if (mode === 'auto') startPhase();
      return;
    }

    index++;
    if (index >= words.length) {
      finish();
      return;
    }
    phase = 'front';
    render();
    saveProgress(false);
    if (mode === 'auto') startPhase();
  }

  function prev() {
    if (!words.length) return;
    stopTimers();
    if (finished) {
      finished = false;
      el.done.hidden = true;
      el.card.hidden = false;
      index = words.length - 1;
    } else if (index > 0) {
      index--;
    }
    phase = 'front';
    paused = false;
    render();
    if (mode === 'auto') startPhase();
    saveProgress(false);
  }

  function render() {
    const word = words[index];
    if (!word) return;
    if (phase !== 'back') el.card.classList.remove('revealed');
    el.front.textContent = word.front;
    el.back.textContent = word.back;
    el.card.classList.toggle('revealed', phase === 'back');
    el.counter.textContent = `${index + 1} / ${words.length}`;
    el.hint.textContent = hintText();
    if (mode === 'manual') {
      el.fill.style.width = `${(((index + 1) / words.length) * 100).toFixed(2)}%`;
    }
  }

  function hintText() {
    if (mode === 'auto') return paused ? '已暂停，点击继续' : '点击暂停';
    return phase === 'back' ? '点击下一个' : '点击显示中文';
  }

  function startPhase() {
    stopTimers();
    paused = false;
    const secs = phase === 'front' ? x : y;
    phaseDur = Math.max(300, secs * 1000);
    phaseStart = performance.now();
    pausedRemain = phaseDur;
    timerId = window.setTimeout(next, phaseDur);
    rafId = requestAnimationFrame(tick);
    el.pause.textContent = '暂停';
    render();
  }

  function tick(now) {
    if (paused || finished) return;
    const progress = Math.min(1, (now - phaseStart) / phaseDur);
    el.fill.style.width = `${(progress * 100).toFixed(2)}%`;
    if (progress < 1) rafId = requestAnimationFrame(tick);
  }

  function stopTimers() {
    if (timerId) {
      clearTimeout(timerId);
      timerId = 0;
    }
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
  }

  function togglePause() {
    if (mode !== 'auto' || finished) return;
    if (!paused) {
      paused = true;
      pausedRemain = Math.max(0, phaseDur - (performance.now() - phaseStart));
      stopTimers();
      el.pause.textContent = '继续';
    } else {
      paused = false;
      phaseDur = pausedRemain;
      phaseStart = performance.now();
      timerId = window.setTimeout(next, phaseDur);
      rafId = requestAnimationFrame(tick);
      el.pause.textContent = '暂停';
    }
    el.hint.textContent = hintText();
  }

  function setMode(nextMode) {
    if (nextMode === mode) return;
    stopTimers();
    paused = false;
    mode = nextMode;
    phase = 'front';
    el.fill.style.width = '0';
    el.pause.textContent = '暂停';
    syncModeUI();
    saveProgress(false);
    if (finished) return;
    render();
    if (mode === 'auto') startPhase();
  }

  function syncModeUI() {
    el.modeButtons.forEach((button) => {
      button.classList.toggle('active', button.dataset.mode === mode);
    });
    el.speed.hidden = mode !== 'auto';
    el.pause.hidden = mode !== 'auto' || finished;
    el.footHint.textContent = mode === 'auto' ? '空格暂停 · ← 上一个' : '空格翻面 · ← 上一个';
  }

  function finish() {
    finished = true;
    stopTimers();
    el.card.hidden = true;
    el.done.hidden = false;
    el.pause.hidden = true;
    el.counter.textContent = `${words.length} / ${words.length}`;
    el.doneMeta.textContent = words.length
      ? `第 ${rangeFrom}–${rangeTo} 个，共 ${words.length} 个词`
      : '这个范围里没有单词。';
    el.fill.style.width = '100%';
    el.hint.textContent = '';
    saveProgress(true);
  }

  function restart() {
    if (!words.length) {
      finish();
      return;
    }
    stopTimers();
    finished = false;
    paused = false;
    index = 0;
    phase = 'front';
    el.done.hidden = true;
    el.card.hidden = false;
    el.pause.hidden = mode !== 'auto';
    el.pause.textContent = '暂停';
    syncModeUI();
    render();
    if (mode === 'auto') startPhase();
    saveProgress(false);
  }

  function showError(message) {
    el.card.hidden = false;
    el.card.classList.remove('revealed');
    el.front.textContent = '加载失败';
    el.back.textContent = message || '请返回后重试';
    el.back.style.opacity = '1';
    el.back.style.transform = 'none';
    el.hint.textContent = '';
    el.counter.textContent = '';
  }

  function saveProgress(done) {
    if (!words.length) return;
    try {
      localStorage.setItem(
        posKey,
        JSON.stringify({
          from: rangeFrom,
          to: rangeTo,
          cursor: done ? words.length : index,
          mode,
        })
      );
    } catch (_) {}
  }

  function readSec(key, def) {
    try {
      return clampSec(localStorage.getItem(key), def);
    } catch (_) {
      return def;
    }
  }

  function clampSec(value, def) {
    const n = parseFloat(value);
    if (!Number.isFinite(n)) return def;
    return Math.min(30, Math.max(0.5, Math.round(n * 2) / 2));
  }
})();
