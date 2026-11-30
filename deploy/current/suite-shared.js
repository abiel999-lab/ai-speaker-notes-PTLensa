(() => {
  'use strict';
  const NOTES = 'https://notepreso.com';
  const FIXER = 'https://fixer.notepreso.com';
  const PRESENTATION = 'https://presentation.notepreso.com';
  const TRANSLATION = 'https://translation.notepreso.com';
  const FIXER_ENABLED = true;

  function footer() {
    const current = document.getElementById('np-global-footer');
    if (current) return;
    const main = document.querySelector('main, [role="main"], .app-main');
    if (!main) return;
    const previous = [...document.querySelectorAll('footer')].filter(node => !node.closest('dialog, [role="dialog"]'));
    previous.forEach(node => { node.dataset.npSuiteFooterHidden = ''; });
    const result = document.createElement('footer');
    result.id = 'np-global-footer';
    result.className = 'np-suite-footer';
    const brand = document.createElement('span');
    brand.textContent = 'NotePreso';
    brand.className = 'np-suite-brand';
    const nav = document.createElement('nav');
    nav.setAttribute('aria-label', 'Footer navigation');
    for (const [label, href] of [
      ['Home', NOTES + '/'], ['Pricing', NOTES + '/pricing'], ['Help', NOTES + '/support'],
      ['Guide', '/how-to'], ['Terms', NOTES + '/terms'], ['Privacy', NOTES + '/privacy'],
      ['Refund Policy', NOTES + '/refund-policy'],
    ]) {
      const link = document.createElement('a');
      link.textContent = label;
      link.href = href;
      nav.append(link);
    }
    result.append(brand, nav);
    const scrollPane = location.origin === PRESENTATION && !previous.length
      ? main.querySelector('.workspace-view:not([hidden])') : null;
    if (scrollPane) scrollPane.append(result);
    else document.body.append(result);
  }

  async function get(url) {
    const response = await fetch(url, {credentials:'include', cache:'no-store', signal:AbortSignal.timeout(7000)});
    if (!response.ok) throw Error('Session check unavailable.');
    return response.json();
  }

  async function signOut() {
    const clients = [
      {origin:NOTES, authority:true},
      {origin:PRESENTATION, presentation:true},
      {origin:TRANSLATION},
      {origin:PRESENTATION, authority:true, updater:true},
    ];
    if (FIXER_ENABLED) clients.push({origin:FIXER, authority:true});
    async function inspect(client) {
      const target = client.origin;
      const local = target === location.origin;
      let sessionPath, logoutPath;
      if (client.updater) {
        sessionPath = '/_notepreso/updater-session';
        logoutPath = '/_notepreso/updater-logout';
      } else {
        sessionPath = local ? (client.authority ? '/api/v1/auth/me' : '/api/session') : '/_notepreso/suite-session';
        logoutPath = local ? (client.authority ? '/api/v1/auth/logout' : '/api/auth/logout') : '/_notepreso/suite-logout';
      }
      const data = await get(target + sessionPath);
      const active = client.presentation ? Boolean(data.user) : data.authenticated === true;
      return {client, active, token: data.csrf_token || data.csrfToken, url: target + logoutPath};
    }
    async function post(entry) {
      const response = await fetch(entry.url, {
        method:'POST', credentials:'include', headers:entry.token ? {'X-CSRF-Token':entry.token} : {},
        signal:AbortSignal.timeout(9000),
      });
      if (!response.ok) throw Error('A workspace could not sign out.');
      return response.json();
    }
    const entries = await Promise.all(clients.map(inspect));
    // First end the separately stored service sessions. Keep the shared
    // authority active until it can issue the Keycloak sign-out handoff.
    await Promise.all(entries.filter(item => item.active && !item.client.authority).map(post));
    const authority = entries.find(item => item.active && item.client.authority) || entries[0];
    const reply = await post(authority);
    const next = new URL(reply.redirect_url, NOTES);
    if (next.origin !== NOTES || !next.pathname.startsWith('/auth/suite/logout/')) {
      throw Error('Keycloak sign-out could not start.');
    }
    // These copied cookies are already revoked on the server. Clear any
    // that are still present before leaving the application.
    await Promise.allSettled(entries.filter(item => item.active && item.client.authority && item !== authority).map(post));
    location.assign(next.href);
  }

  async function syncAccount(localAccount) {
    const guide = document.body.hasAttribute('data-np-sync-guide');
    if (!guide && !document.body.hasAttribute('data-np-sync-workspace')) return;
    if (location.origin !== TRANSLATION && location.origin !== FIXER) return;
    const guard = 'np.guide.sync-attempt';
    if (sessionStorage.getItem(guard) && Date.now() - Number(sessionStorage.getItem(guard)) < 120000) return;
    try {
      const data = await get(NOTES + '/_notepreso/suite-session');
      if (!data.authenticated || (localAccount.authenticated && data.subject === localAccount.subject)) return;
      sessionStorage.setItem(guard, String(Date.now()));
      const start = location.origin === TRANSLATION ? '/auth/login' : '/auth/suite/start';
      location.replace(guide ? start + '?page=guide' : start);
    } catch { /* Public guides stay readable when account sync is unavailable. */ }
  }

  window.NotePresoSuite = {footer, signOut, syncAccount};
})();
