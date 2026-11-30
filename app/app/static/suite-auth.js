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
      if (!response.ok || !['/','/how-to','/deck-update'].includes(session.next)) throw Error();
      location.replace(session.next);
    } catch { status.textContent = 'Your shared session could not be confirmed. Return to the workspace and try again.'; }
  })();
})();
