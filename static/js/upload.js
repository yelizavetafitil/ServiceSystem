(function () {
  window.__uploadsPending = false;

  const ALLOWED_EXT = ['.zpkg', '.zip', '.rar', '.7z', '.pdf', '.log', '.txt', '.png', '.jpg', '.jpeg'];

  function csrfHeaders(extra) {
    const token = document.querySelector('meta[name=csrf-token]')?.content || '';
    return Object.assign({ 'X-CSRFToken': token }, extra || {});
  }

  function isAllowed(name) {
    const lower = name.toLowerCase();
    return ALLOWED_EXT.some(ext => lower.endsWith(ext));
  }

  function syncHidden(hiddenField, ids) {
    if (hiddenField) hiddenField.value = ids.join(',');
  }

  function removeId(ids, id) {
    const idx = ids.indexOf(String(id));
    if (idx >= 0) ids.splice(idx, 1);
  }

  function initUploadZone(opts) {
    const dropzone = document.getElementById(opts.zone || 'dropzone');
    const fileInput = document.getElementById(opts.input || 'file-input');
    const browseBtn = document.getElementById(opts.browse || 'browse-btn');
    const uploadList = document.getElementById(opts.list || 'upload-list');
    const hiddenField = document.getElementById(opts.hidden || 'attachment_ids');
    const context = opts.context || 'ticket';
    if (!dropzone) return;

    const ids = hiddenField?.value ? hiddenField.value.split(',').filter(Boolean) : [];
    const CHUNK = 8 * 1024 * 1024;
    const sessions = JSON.parse(localStorage.getItem('uploadSessions') || '{}');

    // Allow removing already-attached files listed in the page
    document.querySelectorAll('[data-remove-file-id]').forEach(function(btn) {
      btn.addEventListener('click', function() {
        const id = String(btn.getAttribute('data-remove-file-id'));
        removeId(ids, id);
        syncHidden(hiddenField, ids);
        const li = btn.closest('li');
        if (li) li.remove();
        if (typeof validateArmForm === 'function') validateArmForm();
        if (typeof validateForm === 'function') validateForm();
      });
    });

    browseBtn?.addEventListener('click', () => fileInput.click());
    dropzone.addEventListener('dragover', e => { e.preventDefault(); dropzone.classList.add('drag'); });
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('drag'));
    dropzone.addEventListener('drop', e => { e.preventDefault(); dropzone.classList.remove('drag'); handleFiles(e.dataTransfer.files); });
    fileInput?.addEventListener('change', () => handleFiles(fileInput.files));

    async function handleFiles(files) {
      window.__uploadsPending = true;
      if (typeof validateForm === 'function') validateForm();
      if (typeof validateArmForm === 'function') validateArmForm();
      for (const file of files) {
        if (!isAllowed(file.name)) {
          alert('Недопустимый формат: ' + file.name + '. Разрешены: ' + ALLOWED_EXT.join(', '));
          continue;
        }
        await uploadFile(file);
      }
      window.__uploadsPending = false;
      syncHidden(hiddenField, ids);
      if (typeof validateForm === 'function') validateForm();
      if (typeof validateArmForm === 'function') validateArmForm();
    }

    async function uploadFile(file) {
      const key = file.name + '_' + file.size;
      const row = document.createElement('div');
      row.className = 'upload-item';
      row.innerHTML = `<span class="upload-name"></span><div class="progress-bar"><div class="progress-fill" style="width:0%"></div></div><span class="pct">0%</span><span class="speed"></span><button type="button" class="btn-link upload-remove" title="Удалить">✕</button>`;
      row.querySelector('.upload-name').textContent = file.name;
      uploadList.appendChild(row);
      const fill = row.querySelector('.progress-fill');
      const pct = row.querySelector('.pct');
      const speedEl = row.querySelector('.speed');
      const removeBtn = row.querySelector('.upload-remove');

      let fileId = null;
      removeBtn.addEventListener('click', function() {
        if (fileId) removeId(ids, fileId);
        syncHidden(hiddenField, ids);
        row.remove();
        if (typeof validateArmForm === 'function') validateArmForm();
        if (typeof validateForm === 'function') validateForm();
      });

      let sessionId = sessions[key];
      let offset = 0;
      if (sessionId) {
        const st = await fetch('/uploads/status/' + sessionId).then(r => r.json()).catch(() => ({}));
        offset = st.received || 0;
      }
      if (!sessionId || offset === 0) {
        const initRes = await fetch('/uploads/init', {
          method: 'POST',
          headers: csrfHeaders({ 'Content-Type': 'application/json' }),
          body: JSON.stringify({ filename: file.name, total_size: file.size, mime_type: file.type, context }),
        });
        const init = await initRes.json();
        if (!initRes.ok) {
          const err = document.createElement('span');
          err.className = 'upload-error';
          err.textContent = init.error || 'Ошибка';
          row.appendChild(err);
          return;
        }
        sessionId = init.session_id;
        sessions[key] = sessionId;
        localStorage.setItem('uploadSessions', JSON.stringify(sessions));
      }

      while (offset < file.size) {
        const t0 = performance.now();
        const chunk = file.slice(offset, offset + CHUNK);
        const buf = await chunk.arrayBuffer();
        let res = null;
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            const resp = await fetch('/uploads/chunk/' + sessionId, {
              method: 'POST',
              headers: csrfHeaders({ 'Content-Type': 'application/octet-stream', 'X-Offset': String(offset) }),
              body: buf,
            });
            res = await resp.json();
            if (resp.ok) break;
          } catch (err) {
            if (attempt === 2) throw err;
          }
          await new Promise(r => setTimeout(r, 1000 * (attempt + 1)));
        }
        if (!res) {
          row.insertAdjacentHTML('beforeend', '<span class="upload-error">Ошибка загрузки</span>');
          return;
        }
        const dt = (performance.now() - t0) / 1000;
        const bytes = res.received - offset;
        offset = res.received;
        const p = Math.round((offset / file.size) * 100);
        fill.style.width = p + '%';
        pct.textContent = p + '%';
        if (dt > 0) speedEl.textContent = (bytes / dt / 1024 / 1024).toFixed(1) + ' MB/s';
      }

      const fin = await fetch('/uploads/finalize/' + sessionId, {
        method: 'POST',
        headers: csrfHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({}),
      }).then(r => r.json());
      const id = fin.attachment_id || fin.file_id;
      if (id) {
        fileId = String(id);
        ids.push(fileId);
        syncHidden(hiddenField, ids);
      }
      delete sessions[key];
      localStorage.setItem('uploadSessions', JSON.stringify(sessions));
      pct.textContent = '100%';
      speedEl.textContent = '';
      const done = document.createElement('span');
      done.className = 'upload-done';
      done.textContent = 'Готово';
      row.insertBefore(done, removeBtn);
    }
  }

  window.initUploadZone = initUploadZone;
  initUploadZone({});
})();
