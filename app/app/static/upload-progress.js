(() => {
  'use strict';
  function request(url, options, progress) {
    const {signal, headers, body, method='POST', timeout=0} = options;
    return new Promise((resolve, reject) => {
      if (signal?.aborted) { reject(new DOMException('Upload canceled.', 'AbortError')); return; }
      const xhr = new XMLHttpRequest();
      let phase = 'upload';
      const abort = () => xhr.abort();
      const fail = (message, name='Error') => {
        const error = new Error(message);
        error.name = name;
        error.phase = phase;
        reject(error);
      };
      xhr.open(method, url);
      xhr.responseType = 'blob';
      xhr.timeout = timeout;
      new Headers(headers).forEach((value,key) => xhr.setRequestHeader(key,value));
      xhr.upload.addEventListener('progress', event => {
        if (phase === 'upload') progress({phase, loaded:event.loaded, percent:event.lengthComputable ? Math.min(99,Math.floor(100*event.loaded/event.total)) : null});
      });
      xhr.upload.addEventListener('load', () => { phase='analysis'; progress({phase}); });
      xhr.addEventListener('load', () => {
        if (!xhr.status) {fail('Connection interrupted while waiting for the upload response.'); return;}
        const responseHeaders = new Headers();
        for (const row of xhr.getAllResponseHeaders().trim().split(/[\r\n]+/)) {
          const colon = row.indexOf(':');
          if (colon > 0) responseHeaders.append(row.slice(0,colon),row.slice(colon+1).trim());
        }
        const empty = [204,205,304].includes(xhr.status);
        resolve(new Response(empty ? null : xhr.response,{status:xhr.status,headers:responseHeaders}));
      });
      xhr.addEventListener('error', () => fail(phase==='upload'
        ? 'The connection was interrupted during upload. Retry on a stable connection.'
        : 'The server response was interrupted after upload. Check for a saved result before retrying.'));
      xhr.addEventListener('timeout', () => fail(phase==='upload'
        ? 'The upload timed out before the file finished sending.'
        : 'The server took too long after upload. Check for a saved result before retrying.'));
      xhr.addEventListener('abort', () => fail('Upload canceled.','AbortError'));
      xhr.addEventListener('loadend', () => signal?.removeEventListener('abort',abort), {once:true});
      signal?.addEventListener('abort',abort,{once:true});
      progress({phase,percent:0});
      xhr.send(body);
    });
  }
  function describe(progress, analysis='Upload complete. Analyzing the file on the server…') {
    if (progress.phase !== 'upload') return analysis;
    return progress.percent == null ? 'Uploading the file…' : 'Uploading the file… ' + progress.percent + '%';
  }
  function indicator(anchor) {
    const element = document.createElement('progress');
    element.max = 100;
    element.style.width = '100%';
    element.style.accentColor = '#087e8e';
    element.setAttribute('aria-label','File upload and server processing');
    element.hidden = true;
    anchor.after(element);
    return {
      update(progress) {
        element.hidden = false;
        if (progress.percent != null) element.value = progress.percent;
        else element.removeAttribute('value');
      },
      hide() { element.hidden = true; },
      remove() { element.remove(); },
    };
  }
  function multipart(form) {
    // Serialize the multipart framing with Blobs so XHR byte counts can be mapped back to each file.
    const boundary = 'notepreso-' + crypto.randomUUID();
    const encoder = new TextEncoder();
    const parts = [], files = [];
    let offset = 0;
    function append(part) {
      parts.push(part);
      offset += part instanceof Blob ? part.size : part.byteLength;
    }
    for (const [name, value] of form) {
      const file = value instanceof File;
      const filename = file ? value.name.replace(/[\u0000-\u001f\u007f"]/g, '_') : '';
      const prefix = '--' + boundary + '\r\nContent-Disposition: form-data; name="' + name + '"';
      append(encoder.encode(prefix + (file ? '; filename="' + filename + '"\r\nContent-Type: application/octet-stream' : '') + '\r\n\r\n'));
      if (file) files.push({name:value.name, start:offset, size:value.size});
      append(file ? value : encoder.encode(value));
      append(encoder.encode('\r\n'));
    }
    append(encoder.encode('--' + boundary + '--\r\n'));
    const contentType = 'multipart/form-data; boundary=' + boundary;
    return {body:new Blob(parts, {type:contentType}), contentType, files};
  }
  window.NotePresoUpload = {request, describe, indicator, multipart};
})();
