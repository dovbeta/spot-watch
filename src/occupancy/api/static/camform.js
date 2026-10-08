// Спільне для сторінок камер: діалог «Додати / редагувати камеру», бейдж статусу, банер стану системи.
// openCameraDialog(cam | null) → Promise<збережена камера | null>
(() => {
  const html = `
<form class="form-grid" id="cfForm">
  <h3 id="cfTitle"></h3>
  <label>Назва <input id="cfName" maxlength="60" required placeholder="Двір, північ"></label>
  <label>RTSP-адреса
    <input id="cfUrl" class="mono" autocomplete="off" spellcheck="false" placeholder="rtsp://user:password@192.168.1.10:554/Streaming/Channels/101">
    <span class="hint" id="cfUrlHint"></span>
  </label>
  <div class="row"><button type="button" class="btn" id="cfTest">Перевірити підключення</button><span class="hint" id="cfTestMsg"></span></div>
  <div class="frame" id="cfPreview" hidden></div>
  <label>Інтервал опитування, с <input id="cfPoll" type="number" min="1" max="60" step="0.5" required>
    <span class="hint">Як часто брати кадр. Зайнятість змінюється повільно: 2–5 с достатньо.</span></label>
  <label>Примітка <textarea id="cfNote" maxlength="500" placeholder="Де висить, які ряди видно"></textarea></label>
  <label class="check"><input type="checkbox" id="cfEnabled"> Увімкнена</label>
  <div class="msg" id="cfMsg"></div>
  <div class="row" style="justify-content:flex-end">
    <button type="button" class="btn" id="cfCancel">Скасувати</button>
    <button class="btn primary" id="cfSave">Зберегти</button>
  </div>
</form>`;

  async function api(path, opts = {}) {
    if (opts.body && typeof opts.body !== 'string') {
      opts = { ...opts, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(opts.body) };
    }
    const r = await fetch(path, opts);
    let data = null; try { data = await r.json(); } catch {}
    if (!r.ok) {
      const d = data && data.detail;
      throw new Error(typeof d === 'string' ? d : Array.isArray(d) ? d.map(x => x.msg).join('; ') : 'помилка ' + r.status);
    }
    return data;
  }
  window.api = api;

  window.openCameraDialog = cam => new Promise(resolve => {
    const dlg = document.createElement('dialog');
    dlg.className = 'sheet';
    dlg.innerHTML = html;
    document.body.appendChild(dlg);
    const $ = id => dlg.querySelector('#' + id);
    const say = (id, text, kind) => {
      $(id).textContent = text;
      $(id).className = (id === 'cfMsg' ? 'msg' : 'hint') + (kind ? ' ' + kind : '');
    };
    $('cfTitle').textContent = cam ? `Камера «${cam.name}»` : 'Нова камера';
    $('cfName').value = cam ? cam.name : '';
    $('cfPoll').value = cam ? cam.poll_interval_s : 3;
    $('cfNote').value = (cam && cam.note) || '';
    $('cfEnabled').checked = cam ? cam.enabled : true;
    $('cfUrl').required = !cam;
    $('cfUrlHint').textContent = cam
      ? `Зараз: ${cam.rtsp_url_masked}. Залиште порожнім, щоб не змінювати (пароль не показується).`
      : 'Hikvision: …/Streaming/Channels/101 (основний потік). Dahua: …/cam/realmonitor?channel=1&subtype=0.';
    let result = null;
    const close = () => { dlg.close(); dlg.remove(); resolve(result); };
    $('cfCancel').onclick = close;
    dlg.addEventListener('cancel', e => { e.preventDefault(); close(); });

    $('cfTest').onclick = async () => {
      const url = $('cfUrl').value.trim();
      if (!url && !cam) { say('cfTestMsg', 'Спершу введіть адресу', 'bad'); return; }
      $('cfTest').disabled = true;
      say('cfTestMsg', 'Підключаюся до камери… (до 15 с)');
      $('cfPreview').hidden = true;
      try {
        const r = url ? await api('/api/cameras/test', { method: 'POST', body: { rtsp_url: url } })
                      : await api(`/api/cameras/${cam.id}/test`, { method: 'POST' });
        if (r.ok) {
          say('cfTestMsg', `✓ Працює: ${r.width}×${r.height}`, 'ok');
          const img = new Image();
          img.src = r.image;
          img.alt = 'Кадр з камери';
          $('cfPreview').replaceChildren(img);
          $('cfPreview').hidden = false;
        } else say('cfTestMsg', r.error, 'bad');
      } catch (err) { say('cfTestMsg', err.message, 'bad'); }
      $('cfTest').disabled = false;
    };

    $('cfForm').onsubmit = async e => {
      e.preventDefault();
      const body = { name: $('cfName').value.trim(), poll_interval_s: +$('cfPoll').value,
                     note: $('cfNote').value.trim() || null, enabled: $('cfEnabled').checked };
      const url = $('cfUrl').value.trim();
      if (url) body.rtsp_url = url;
      $('cfSave').disabled = true;
      try {
        result = cam ? await api(`/api/cameras/${cam.id}`, { method: 'PATCH', body })
                     : await api('/api/cameras', { method: 'POST', body });
        close();
      } catch (err) {
        say('cfMsg', err.message, 'bad');
        $('cfSave').disabled = false;
      }
    };
    dlg.showModal();
  });

  window.STATUS_LABEL = { online: 'онлайн', degraded: 'проблема з кадром', offline: "немає зв'язку",
                          displaced: 'камеру зрушено', disabled: 'вимкнена' };
  window.statusBadge = cam => {
    const s = document.createElement('span');
    s.className = `st ${cam.status}` + (cam.stale ? ' stale' : '');
    s.textContent = STATUS_LABEL[cam.status] || cam.status;
    if (cam.stale) s.title = 'Обробник камер не працює — статус може бути застарілим';
    return s;
  };
  window.ago = iso => {
    if (!iso) return '—';
    const s = Math.max(0, (Date.now() - new Date(iso)) / 1000);
    if (s < 60) return `${Math.round(s)} с тому`;
    if (s < 3600) return `${Math.round(s / 60)} хв тому`;
    if (s < 86400) return `${Math.round(s / 3600)} год тому`;
    return new Date(iso).toLocaleString('uk-UA', { dateStyle: 'short', timeStyle: 'short' });
  };
  // Банер, якщо воркер не працює або go2rtc недоступний: тоді статуси й кадри камер не оновлюються.
  window.systemBanner = async el => {
    try {
      const s = await api('/api/system');
      const msgs = [];
      if (!s.worker_alive) msgs.push('Обробник камер (worker) не працює — статуси й кадри не оновлюються.');
      if (!s.go2rtc.ok) msgs.push('go2rtc недоступний: ' + s.go2rtc.error);
      el.textContent = msgs.join(' ');
      el.hidden = !msgs.length;
    } catch {}
  };
})();
