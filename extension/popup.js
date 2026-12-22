// Terminator v2 MV3 Extension — exact domain allowlist per platform.
const PLATFORM_DOMAINS = {
  x: ['.x.com', 'x.com', '.twitter.com', 'twitter.com'],
  instagram: ['.instagram.com', 'instagram.com'],
  facebook: ['.facebook.com', 'facebook.com'],
  reddit: ['.reddit.com', 'reddit.com'],
};

function isAllowedDomain(domain, allowlist) {
  const norm = String(domain || '').toLowerCase().replace(/^\./, '');
  if (!norm) return false;
  return allowlist.some((allowed) => {
    const base = allowed.toLowerCase().replace(/^\./, '');
    return norm === base || norm.endsWith('.' + base);
  });
}

function mapSameSite(sameSite) {
  const val = String(sameSite || '').toLowerCase();
  if (val === 'no_restriction' || val === 'none') return 'None';
  if (val === 'strict') return 'Strict';
  return 'Lax';
}

function toPlaywrightCookie(c) {
  return {
    name: c.name,
    value: c.value,
    domain: c.domain,
    path: c.path || '/',
    expires: typeof c.expirationDate === 'number' && c.expirationDate > 0 ? c.expirationDate : -1,
    httpOnly: Boolean(c.httpOnly),
    secure: Boolean(c.secure),
    sameSite: mapSameSite(c.sameSite),
  };
}

const sendBtn = document.getElementById('send-btn');
const statusEl = document.getElementById('status');

function setStatus(text, kind) {
  statusEl.textContent = text;
  statusEl.className = 'status' + (kind ? ' ' + kind : '');
}

sendBtn.addEventListener('click', async () => {
  const platform = document.getElementById('platform').value;
  const code = document.getElementById('code').value.trim();
  const endpoint = document.getElementById('endpoint').value.trim().replace(/\/$/, '');

  if (!code) {
    setStatus('Enter the one-time code from Terminator v2.', 'err');
    return;
  }

  const allowlist = PLATFORM_DOMAINS[platform];
  if (!allowlist) {
    setStatus('Unsupported platform.', 'err');
    return;
  }

  sendBtn.disabled = true;
  setStatus('Reading cookies for ' + platform + '…', '');

  try {
    const collected = new Map();
    for (const domain of allowlist) {
      const bare = domain.replace(/^\./, '');
      const list = await chrome.cookies.getAll({ domain: bare });
      for (const cookie of list) {
        if (!isAllowedDomain(cookie.domain, allowlist)) continue;
        const key = `${cookie.domain}|${cookie.path}|${cookie.name}`;
        if (!collected.has(key)) {
          collected.set(key, toPlaywrightCookie(cookie));
        }
      }
    }

    const cookies = Array.from(collected.values());
    if (cookies.length === 0) {
      setStatus(`No cookies found for ${platform}. Are you logged in?`, 'err');
      return;
    }

    setStatus(`Sending ${cookies.length} cookie(s) to local app…`, '');
    const res = await fetch(`${endpoint}/api/accounts/connect/extension`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code, platform, cookies }),
    });

    const body = await res.json().catch(() => ({ detail: res.statusText }));
    if (!res.ok) {
      setStatus(body.detail || `Failed (${res.status})`, 'err');
      return;
    }

    const handle = body.account?.handle ? ` as ${body.account.handle}` : '';
    setStatus(`Connected ${platform}${handle} (${body.account?.status}).`, 'ok');
    document.getElementById('code').value = '';
  } catch (err) {
    setStatus(`Error: ${err.message || err}`, 'err');
  } finally {
    sendBtn.disabled = false;
  }
});
