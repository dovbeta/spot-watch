// Спільне для всіх сторінок порталу: меню розділів і хто увійшов (у шапці), вихід, приховування того,
// на що бракує прав, і перехід на сторінку входу, якщо сесія закінчилась.
//   data-min-role="operator|admin" на елементі — показується лише при достатній ролі;
//   на <body> — уся сторінка лише для цієї ролі (інакше — повідомлення).
(() => {
  const ROLES = ['viewer', 'operator', 'admin'];
  // [адреса, назва, мінімальна роль]
  const NAV = [
    ['/', 'Огляд', 'viewer'],
    ['/stats', 'Статистика', 'viewer'],
    ['/cameras', 'Камери', 'operator'],
    ['/accuracy', 'Точність', 'operator'],
    ['/users', 'Користувачі', 'admin'],
  ];
  const isCurrent = href => location.pathname === href || (href !== '/' && location.pathname.startsWith(href + '/'));
  const atLeast = (role, need) => ROLES.indexOf(role) >= ROLES.indexOf(need);
  const toLogin = () => {
    location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search + location.hash);
  };

  const origFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const r = await origFetch(...args);
    if (r.status === 401) toLogin();
    return r;
  };

  window.ME = origFetch('/auth/me').then(r => {
    if (r.status === 401) { toLogin(); return new Promise(() => {}); }
    if (!r.ok) throw new Error(r.status);
    return r.json();
  });

  // data-label для table.stack (на телефоні рядок таблиці показується карткою з підписами колонок):
  // беремо назву з заголовка таблиці, якщо сторінка не задала свою
  const labelRows = root => root.querySelectorAll('table.stack').forEach(t => {
    const heads = [...t.querySelectorAll('thead th')].map(th => th.textContent.trim());
    t.querySelectorAll('tbody tr').forEach(tr => [...tr.children].forEach((td, i) => {
      if (!td.hasAttribute('data-label')) td.dataset.label = heads[i] || '';
      td.classList.toggle('td-empty', !td.children.length && !td.textContent.trim());
    }));
  });
  const watchTables = () => {
    labelRows(document);
    let queued = false;
    new MutationObserver(() => {
      if (queued) return;
      queued = true;
      queueMicrotask(() => { queued = false; labelRows(document); });
    }).observe(document.body, { childList: true, subtree: true });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watchTables);
  else watchTables();

  const apply = me => {
    document.querySelectorAll('[data-min-role]').forEach(el => {
      if (el !== document.body && !atLeast(me.role, el.dataset.minRole)) el.hidden = true;
    });
    const need = document.body.dataset.minRole;
    if (need && !atLeast(me.role, need)) {
      document.body.classList.add('auth-no');  // клас, а не hidden: скрипти сторінки не «відкриють» блоки
      const d = document.createElement('div');
      d.className = 'auth-denied';
      d.textContent = 'Недостатньо прав для цієї сторінки. Зверніться до адміністратора.';
      document.body.appendChild(d);
    }
    const header = document.querySelector('header');
    if (!header) return;
    if (!header.querySelector('.sp')) {
      const sp = document.createElement('span');
      sp.className = 'sp';
      sp.style.flex = '1';
      header.appendChild(sp);
    }
    // на телефоні меню сховане за «☰» (панель розгортається під шапкою); з 960px — у рядок
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'nav-toggle';
    toggle.textContent = '☰';
    toggle.setAttribute('aria-label', 'Меню');
    toggle.setAttribute('aria-expanded', 'false');
    toggle.onclick = () => {
      const open = header.classList.toggle('nav-open');
      toggle.setAttribute('aria-expanded', String(open));
      toggle.firstChild.textContent = open ? '✕' : '☰';
    };
    header.prepend(toggle);
    const panel = document.createElement('div');
    panel.className = 'nav-panel';
    const nav = document.createElement('nav');
    nav.className = 'app-nav';
    NAV.filter(([, , need]) => atLeast(me.role, need)).forEach(([href, label]) => {
      const a = document.createElement('a');
      a.href = href;
      a.textContent = label;
      if (isCurrent(href)) a.setAttribute('aria-current', 'page');
      nav.appendChild(a);
    });
    panel.appendChild(nav);
    header.appendChild(panel);
    const box = document.createElement('span');
    box.className = 'auth-box';
    const a = document.createElement('a');
    a.href = '/users';
    a.className = 'auth-user';
    a.title = 'Обліковий запис';
    a.textContent = '👤 ' + (me.display_name || me.username);
    const role = document.createElement('span');
    role.className = 'auth-role';
    role.textContent = me.role_label;
    a.appendChild(role);
    const out = document.createElement('button');
    out.type = 'button';
    out.textContent = 'Вийти';
    out.onclick = async () => {
      try { await origFetch('/auth/logout', { method: 'POST' }); } catch {}
      location.href = '/login';
    };
    box.append(a, out);
    panel.appendChild(box);
  };

  window.ME.then(me => {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => apply(me));
    else apply(me);
  }).catch(() => {});
})();
