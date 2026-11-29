(() => {
  'use strict';

  async function api(path, options) {
    let res;
    try {
      res = await fetch(path, options);
    } catch (_) {
      throw new Error('网络请求失败，请稍后重试');
    }
    let data = null;
    const text = await res.text();
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_) {
        data = null;
      }
    }
    if (!res.ok || (data && data.ok === false)) {
      const message = (data && (data.error || data.message)) || `请求失败（HTTP ${res.status}）`;
      throw new Error(message);
    }
    return data;
  }

  function qs(name) {
    return new URLSearchParams(window.location.search).get(name) || '';
  }

  function keyOf(name) {
    const bytes = new TextEncoder().encode(name);
    let binary = '';
    bytes.forEach((byte) => {
      binary += String.fromCharCode(byte);
    });
    return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function flash(el, text, kind) {
    if (!el) return;
    el.textContent = text;
    el.className = kind === 'err' ? 'flash flash-err' : 'flash';
    el.hidden = !text;
  }

  window.WC = { api, qs, keyOf, flash };
})();
