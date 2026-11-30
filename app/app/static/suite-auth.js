(() => {
  const logout = document.querySelector('#np-keycloak-logout');
  if (logout) { logout.submit(); return; }
  const status = document.querySelector('[data-suite-callback]');
  const code = new URLSearchParams(location.hash.slice(1)).get('code');
  history.replaceState(null, '', location.pathname);
  if (!status || !code) {
    if (status) status.textContent = 'Sign-in expired. Return to the workspace and try again.';
    return;
  }
  void (async () => {
    try {
      const response = await fetch(status.dataset.suiteCallback, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({code}),
      });
      const session = await response.json();
      const next = session.next;
      const workspace = ['/','/how-to','/deck-update'].includes(next);
      const handoff = /^\/deck-update#handoff=[0-9a-f-]{36}$/.test(next);
      const draft = /^\/app\?draft=[0-9a-f]{8}-[0-9a-f]{4}-8[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}(?:#handoff=[0-9a-f-]{36})?$/.test(next);
      if (!response.ok || (!workspace && !handoff && !draft)) throw Error();
      location.replace(next);
    } catch { status.textContent = 'Your shared session could not be confirmed. Return to the workspace and try again.'; }
  })();
})();
