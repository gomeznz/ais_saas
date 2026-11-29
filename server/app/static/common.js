// Shared by every page: API helper, sign-in check and the top bar.
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

async function api(path, method = 'GET', body) {
  const res = await fetch(path, {
    method, credentials: 'same-origin',
    headers: body ? {'Content-Type': 'application/json'} : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (e) {}
  if (res.status === 401 && !path.startsWith('/api/login')) { location.href = '/login'; throw new Error('Not signed in'); }
  if (!res.ok) {
    let d = data && data.detail;
    if (Array.isArray(d)) d = d.map(x => (x.loc ? x.loc.slice(-1)[0] + ': ' : '') + x.msg).join('; ');
    throw new Error(d || ('Request failed (' + res.status + ')'));
  }
  return data;
}

const LOGO = '<svg class="logo" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><circle cx="12" cy="12" r="2.4" fill="currentColor"/><path d="M6.6 6.6a7.6 7.6 0 0 0 0 10.8M17.4 6.6a7.6 7.6 0 0 1 0 10.8M3.6 3.6a11.9 11.9 0 0 0 0 16.8M20.4 3.6a11.9 11.9 0 0 1 0 16.8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';

// adminOnly pages send ordinary users back to the dashboard.
async function startPage(active, adminOnly = false) {
  const st = await api('/api/state');
  if (st.setup_needed) { location.href = '/setup'; return null; }
  if (!st.user) { location.href = '/login'; return null; }
  if (adminOnly && !st.is_admin) { location.href = '/'; return null; }
  const bar = document.createElement('header');
  bar.className = 'bar';
  const links = [['/', 'Dashboard'], ['/map', 'Live map']];
  links.push(['/nodes', st.is_admin ? 'Receivers' : 'My receivers']);
  if (st.is_admin) links.push(['/users', 'Users'], ['/settings', 'Settings']);
  bar.innerHTML = `<a class="brand" href="/">${LOGO}<span>AIS Platform</span></a><nav>` +
    links.map(([h, t]) => `<a href="${h}" class="${h === active ? 'on' : ''}">${t}</a>`).join('') +
    `</nav><a class="who ${active === '/account' ? 'on' : ''}" href="/account" title="Your account">${esc(st.user)}</a><button id="signout">Sign out</button>`;
  document.body.prepend(bar);
  document.getElementById('signout').onclick = async () => { await api('/api/logout', 'POST'); location.href = '/login'; };
  return st;
}

function ago(seconds) {
  if (seconds == null) return 'never';
  if (seconds < 0) seconds = 0;
  if (seconds < 90) return Math.round(seconds) + ' s ago';
  if (seconds < 5400) return Math.round(seconds / 60) + ' min ago';
  if (seconds < 172800) return Math.round(seconds / 3600) + ' h ago';
  return Math.round(seconds / 86400) + ' days ago';
}
