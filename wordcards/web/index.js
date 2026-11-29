(() => {
  'use strict';

  const { api, qs, keyOf, flash } = window.WC;
  const form = document.getElementById('import-form');
  const fileInput = document.getElementById('file');
  const nameInput = document.getElementById('name');
  const button = document.getElementById('import-btn');
  const listBox = document.getElementById('lists');
  const empty = document.getElementById('empty');
  const meta = document.getElementById('list-meta');
  const flashEl = document.getElementById('flash');

  init();

  function init() {
    if (qs('msg')) flash(flashEl, qs('msg'), 'ok');
    if (qs('err')) flash(flashEl, qs('err'), 'err');
    form.addEventListener('submit', onImport);
    loadLists();
  }

  async function loadLists() {
    try {
      const data = await api('api/lists');
      render(data.lists || [], data.total || 0);
    } catch (err) {
      flash(flashEl, err.message, 'err');
    }
  }

  function render(lists, total) {
    listBox.replaceChildren();
    empty.hidden = lists.length > 0;
    meta.textContent = lists.length ? `${lists.length} 个词库 · ${total} 个词` : '';

    const frag = document.createDocumentFragment();
    lists.forEach((item) => {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.className = 'list-card';
      a.href = `list.html?key=${item.key || keyOf(item.name)}`;

      const name = document.createElement('span');
      name.className = 'list-name';
      name.textContent = item.name;

      const count = document.createElement('span');
      count.className = 'list-meta';
      count.textContent = `${item.count} 个词`;

      a.append(name, count);
      li.appendChild(a);
      frag.appendChild(li);
    });
    listBox.appendChild(frag);
  }

  async function onImport(event) {
    event.preventDefault();
    flash(flashEl, '', 'ok');

    const file = fileInput.files && fileInput.files[0];
    if (!file) {
      flash(flashEl, '请选择一个 CSV 文件', 'err');
      return;
    }
    if (file.size > 2 * 1024 * 1024) {
      flash(flashEl, 'CSV 超过 2 MB，请拆分后再导入', 'err');
      return;
    }

    button.disabled = true;
    button.textContent = '导入中…';
    try {
      let url = `api/import?filename=${keyOf(file.name)}`;
      const name = nameInput.value.trim();
      if (name) url += `&name=${keyOf(name)}`;

      const data = await api(url, {
        method: 'POST',
        headers: { 'Content-Type': 'text/csv' },
        body: file,
      });
      flash(flashEl, data.message || '导入成功', 'ok');
      form.reset();
      await loadLists();
    } catch (err) {
      flash(flashEl, err.message, 'err');
    } finally {
      button.disabled = false;
      button.textContent = '导入';
    }
  }
})();
