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

async function startPage(active) {
  const st = await api('/api/state');
  if (st.setup_needed) { location.href = '/setup'; return null; }
  if (!st.user) { location.href = '/login'; return null; }
  const bar = document.createElement('header');
  bar.className = 'bar';
  const links = [['/', 'Live map'], ['/nodes', 'Nodes'], ['/settings', 'Settings']];
  bar.innerHTML = '<span class="brand">AIS Platform</span><nav>' +
    links.map(([h, t]) => `<a href="${h}" class="${h === active ? 'on' : ''}">${t}</a>`).join('') +
    `</nav><span class="who">${esc(st.user)}</span><button id="signout">Sign out</button>`;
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
