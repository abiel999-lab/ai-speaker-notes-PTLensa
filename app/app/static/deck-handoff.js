(() => {
  const origin = 'https://presentation.notepreso.com';
  const url = new URL(location.href);
  const nonce = new URLSearchParams(url.hash.slice(1)).get('handoff') || url.searchParams.get('handoff');
  const source = window.opener;
  if (!nonce || !/^[0-9a-f-]{36}$/.test(nonce) || !source) return;

  function receive(event) {
    if (event.origin !== origin || event.source !== source || event.data?.nonce !== nonce) return;
    if (event.data.type !== 'notepreso:deck') return;
    const file = event.data.file;
    if (!(file instanceof File) || !/\.pptx$/i.test(file.name) || !file.size || file.size > 30 * 1024 * 1024) return;
    window.removeEventListener('message', receive);
    url.searchParams.delete('handoff');
    history.replaceState(null, '', url.pathname + url.search);
    window.opener = null;
    document.dispatchEvent(new CustomEvent('notepreso:deck', {detail: file}));
  }
  window.addEventListener('message', receive);
  document.addEventListener('DOMContentLoaded', () => {
    source.postMessage({type: 'notepreso:ready', nonce}, origin);
  }, {once: true});
})();
