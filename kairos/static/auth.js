(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  let csrf, busy = false;
  async function api(path, body) {
    const res = await fetch(`/auth/${path}`, body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json', ...(csrf ? {'X-CSRF-Token':csrf} : {})}, body:JSON.stringify(body)});
    if (!res.ok) {
      if (res.status === 401 && $('who') && (res.headers.get('Content-Type') || '').includes('application/json')) location.replace('/login');
      throw new Error((res.headers.get('Content-Type') || '').includes('application/json') ? 'Sign in required' : await res.text());
    }
    return res.json();
  }
  async function act(fn) {
    if (busy) return;
    busy = true; $('status').textContent = '';
    try { await fn(); }
    catch (err) { $('status').textContent = err.name === 'NotAllowedError' ? 'Security-key request canceled, timed out, or unavailable.' : err.message; }
    finally { busy = false; }
  }
  function supported(method) {
    if (!window.isSecureContext || !window.PublicKeyCredential?.[method] || !PublicKeyCredential.prototype.toJSON) throw new Error('Use a current WebAuthn-capable browser over HTTPS (or localhost).');
  }
  function password() {
    const input = $('current'), value = input.value;
    if (!value) { input.focus(); throw new Error('Confirm your password first.'); }
    input.value = ''; return value;
  }
  if ($('login')) {
    let username;
    function showPassword() {
      $('heading').textContent = 'Enter your password';
      $('key-recovery').hidden = true; $('status').textContent = '';
      $('password-username').value = username;
      $('password-login').hidden = false; $('password').focus();
    }
    async function begin(name) {
      const options = await api('login/begin', {username:name});
      username = name; $('identity').textContent = name;
      $('login').hidden = true; $('next-step').hidden = false;
      if (options.method === 'password') { showPassword(); return; }
      $('heading').textContent = 'Use your security key';
      $('status').textContent = 'Follow your browser’s security-key prompt.';
      $('key-recovery').hidden = true;
      try {
        supported('parseRequestOptionsFromJSON');
        const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(options.publicKey);
        const assertion = await navigator.credentials.get({publicKey});
        await api('key/finish', assertion.toJSON()); location.replace('/');
      } catch (error) {
        $('key-recovery').hidden = false; $('retry-key').focus(); throw error;
      }
    }
    $('login').addEventListener('submit', event => {
      event.preventDefault(); act(() => begin($('username').value));
    });
    $('retry-key').addEventListener('click', () => act(() => begin(username)));
    $('use-password').addEventListener('click', () => act(showPassword));
    $('password-login').addEventListener('submit', event => {
      event.preventDefault(); act(async () => {
        const value = $('password').value; $('password').value = ''; $('password').focus();
        await api('password', {username, password:value}); location.replace('/');
      });
    });
    return;
  }
  async function refresh() {
    const data = await api('account'); csrf = data.csrf; $('who').textContent = data.username;
    $('add').disabled = data.keys.length >= 5; $('keys').replaceChildren();
    for (const key of data.keys) {
      const item = document.createElement('li'), label = document.createElement('label'), name = document.createElement('input');
      label.textContent = 'Registered key name'; name.value = key.name; name.maxLength = 64; label.append(name); item.append(label);
      for (const action of ['Rename', 'Remove']) {
        const btn = document.createElement('button'); btn.type = 'button'; btn.className = 'secondary'; btn.textContent = action;
        btn.addEventListener('click', () => act(async () => {
          if (action === 'Remove' && !window.confirm(`Remove ${key.name} from this account?`)) return;
          await api(`keys/${action.toLowerCase()}`, {id:key.id, name:name.value, password:password()}); await refresh(); $('status').textContent = 'Key list updated.';
        })); item.append(btn);
      }
      $('keys').append(item);
    }
  }
  $('logout').addEventListener('click', () => act(async () => { await api('logout', {}); location.replace('/login'); }));
  $('add-key').addEventListener('submit', event => {
    event.preventDefault(); act(async () => {
      supported('parseCreationOptionsFromJSON');
      const {publicKey} = await api('enroll/begin', {name:$('name').value, password:password()});
      const cred = await navigator.credentials.create({publicKey:PublicKeyCredential.parseCreationOptionsFromJSON(publicKey)});
      await api('enroll/finish', cred.toJSON()); $('name').value = ''; await refresh(); $('status').textContent = 'Security key added.';
    });
  });
  act(refresh);
})();
