const $ = (s, r = document) => r.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const money = (n) => '₹' + Number(n || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const show = (sel, on) => $(sel).classList.toggle('hidden', !on);
const safe = (fn) => async (...a) => { try { await fn(...a); } catch (e) { alert(e.message); } };
const spin = (dark = false) => `<span class="spin${dark ? ' dark' : ''}" aria-hidden="true"></span>`;
const isValidEmail = (s) => /^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/.test(String(s || '').trim()) && !String(s || '').includes('..');
const isValidPhone = (s) => /^\d{10}$/.test(String(s || '').trim());
function passwordError(raw) {
  const pw = String(raw || '');
  if (/\s/.test(pw)) return 'Password cannot contain spaces';
  if (pw.length < 8 || !/[A-Za-z]/.test(pw) || !/\d/.test(pw) || !/[^A-Za-z0-9]/.test(pw)) {
    return 'Password must be at least 8 characters with a letter, a number, and a special character (e.g. Shop@123)';
  }
  return '';
}
function updatePwHint(el, hintEl, example = 'Shop@123') {
  if (!hintEl) return;
  const val = String(el?.value || '');
  const ok = val.length > 0 && !passwordError(val);
  hintEl.classList.toggle('ok', ok);
  hintEl.textContent = ok
    ? 'Strong password — meets all rules'
    : `Min 8 chars with a letter, a number & a special char (e.g. ${example})`;
}

document.addEventListener('input', (e) => {
  const el = e.target;
  if (!el || el.tagName !== 'INPUT') return;
  if (el.type === 'tel' || el.getAttribute('inputmode') === 'numeric') {
    const maxLen = el.maxLength > 0 ? el.maxLength : 10;
    const cleaned = el.value.replace(/\D/g, '').slice(0, maxLen);
    if (el.value !== cleaned) el.value = cleaned;
  }
});

let user = null, cfg = {}, needsSetup = false, loginMode = 'login', otpSent = false, resendTimer = null;
let billTabs = [], activeBillId = 0, nextBillTabSeq = 1;
let aiMessages = [], aiStatusInfo = null;
const getCache = new Map(), inflightGet = new Map();
let loaderCount = 0;

function showLoader(msg = 'Loading...') {
  loaderCount += 1;
  const el = $('#appLoader'), txt = $('#loaderText');
  if (txt) txt.textContent = msg;
  if (el) el.classList.remove('hidden');
}

function hideLoader() {
  loaderCount = Math.max(0, loaderCount - 1);
  if (loaderCount === 0) {
    const el = $('#appLoader');
    if (el) el.classList.add('hidden');
  }
}

async function withLoader(msg, fn) {
  showLoader(msg);
  try { return await fn(); } finally { hideLoader(); }
}

function defaultLoaderText(path, method) {
  if (path === '/auth/send-otp') return 'Sending verification code...';
  if (path === '/auth/register-shop') return 'Verifying & creating shop...';
  if (path === '/auth/login') return 'Signing in...';
  if (path === '/auth/logout') return 'Signing out...';
  if (path === '/bills') return 'Saving bill...';
  if (path === '/purchases') return 'Saving purchase...';
  if (path === '/support') return 'Sending report...';
  return method === 'DELETE' ? 'Deleting...' : 'Saving...';
}

function resetBillTabs() {
  nextBillTabSeq = 1;
  billTabs = [{ id: 1, label: 'Bill #1', cart: [], customerName: '', customerPhone: '', discount: '0', paymentMode: 'cash' }];
  activeBillId = 1;
}
resetBillTabs();

async function api(path, { method = 'GET', body, loader } = {}) {
  if (method === 'GET' && inflightGet.has(path)) return inflightGet.get(path);
  const useLoader = loader !== false && (Boolean(loader) || method !== 'GET');
  const run = (async () => {
    if (useLoader) showLoader(typeof loader === 'string' ? loader : defaultLoaderText(path, method));
    try {
      const r = await fetch('/api' + path, {
        method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined,
      });
      const d = await r.json().catch(() => ({}));
      if (r.status === 401 && user) { user = null; try { localStorage.removeItem('nb_auth'); } catch {} getCache.clear(); showLogin(); }
      if (!r.ok) throw new Error(d.message || 'Request failed');
      if (method === 'GET') {
        if (path !== '/init') getCache.set(path, d);
      } else if (path === '/support') {
        getCache.delete('/support');
      } else {
        getCache.clear();
      }
      return d;
    } finally {
      if (useLoader) hideLoader();
    }
  })();
  if (method === 'GET') {
    inflightGet.set(path, run);
    try { return await run; } finally { inflightGet.delete(path); }
  }
  return run;
}

function bgRefresh(path, routeHash, onFresh) {
  api(path).then((fresh) => {
    if ((location.hash || '#/') === routeHash) onFresh(fresh);
  }).catch(() => { });
}

async function swrFetch(path, routeHash, onData) {
  const cached = getCache.get(path);
  if (cached !== undefined) {
    onData(cached);
    bgRefresh(path, routeHash, onData);
    return;
  }
  const fresh = await api(path);
  if ((location.hash || '#/') === routeHash) onData(fresh);
}

/* ---------- login / app shell ---------- */
const todayIstStr = () => new Date(Date.now() + 5.5 * 3600 * 1000).toISOString().slice(0, 10);
function setAuthHint(on) {
  try {
    if (on) { localStorage.setItem('nb_auth', '1'); localStorage.setItem('nb_auth_date', todayIstStr()); }
    else { localStorage.removeItem('nb_auth'); localStorage.removeItem('nb_auth_date'); }
  } catch { }
}
async function init() {
  const hadAuth = (() => {
    try { return localStorage.getItem('nb_auth') === '1' && localStorage.getItem('nb_auth_date') === todayIstStr(); }
    catch { return false; }
  })();
  if (!hadAuth) {
    cfg = { appName: 'NexaBill' };
    showLogin();
  }
  try {
    cfg = await api('/init', { loader: hadAuth ? 'Opening NexaBill...' : false });
    user = cfg.user; needsSetup = cfg.needsSetup;
    setAuthHint(Boolean(user));
    document.title = user ? `${cfg.shop} — ${cfg.appName || 'NexaBill'}` : (cfg.appName || 'NexaBill');
    if (user) {
      startApp();
    } else if (hadAuth) {
      showLogin();
    } else if (needsSetup && !$('#loginForm input[name="email"]').value) {
      setLoginMode('register');
    }
  } catch (e) {
    if (hadAuth) document.body.innerHTML = `<p class="err" style="padding:20px">Cannot reach server: ${esc(e.message)}</p>`;
  }
}
function stopResendTimer() {
  if (resendTimer) { clearInterval(resendTimer); resendTimer = null; }
  const btn = $('#resendOtp');
  if (btn) { btn.disabled = false; btn.textContent = 'Resend'; }
}
function startResendTimer(secs = 60) {
  stopResendTimer();
  let left = secs;
  const btn = $('#resendOtp');
  const tick = () => {
    if (left <= 0) { stopResendTimer(); return; }
    btn.disabled = true;
    btn.textContent = `Resend (${left}s)`;
    left -= 1;
  };
  tick();
  resendTimer = setInterval(tick, 1000);
}
function resetOtpState() {
  otpSent = false;
  stopResendTimer();
  show('#otpBox', false);
  $('#otpInput').required = false;
  $('#otpInput').value = '';
  $('#otpInfo').textContent = '';
  if (loginMode === 'register') $('#loginBtn').textContent = 'Send email code';
}

function setLoginMode(mode) {
  loginMode = mode;
  const isReg = mode === 'register';
  const appTitle = cfg.appName || 'NexaBill';
  $('#tabLogin').classList.toggle('active', !isReg);
  $('#tabReg').classList.toggle('active', isReg);
  $('#loginTitle').textContent = isReg ? `Register on ${appTitle}` : appTitle;
  $('#loginHint').textContent = isReg
    ? 'Create a separate shop account. We will send a verification code to your email.'
    : 'Sign in with your shop owner or staff email.';
  $('#loginModePill').textContent = isReg ? 'New Shop Registration' : 'Staff & Owner Sign In';
  $('#loginModePill').className = isReg ? 'badge warn' : 'badge up';
  show('#shopBox', isReg);
  show('#nameBox', isReg);
  show('#pwRuleHint', isReg);
  const pwEl = $('#loginPw');
  if (pwEl) {
    pwEl.minLength = isReg ? 8 : 1;
    pwEl.placeholder = isReg ? 'Min 8 chars (e.g. Shop@123)' : 'Enter your password';
  }
  updatePwHint(pwEl, $('#pwRuleHint'));
  $('#shopBox input[name="shopName"]').required = isReg;
  $('#shopBox input[name="shopAddress"]').required = isReg;
  $('#shopBox input[name="shopPhone"]').required = isReg;
  $('#nameBox input').required = isReg;
  resetOtpState();
  $('#loginBtn').textContent = isReg ? 'Send email code' : 'Login';
  $('#loginErr').textContent = '';
}
function clearLoginCreds(onlyUnfocused = false) {
  const form = $('#loginForm');
  if (!form) return;
  const emailEl = form.querySelector('input[name="email"]');
  const pwEl = $('#loginPw');
  if (!onlyUnfocused || document.activeElement !== emailEl) {
    if (emailEl) emailEl.value = '';
  }
  if (!onlyUnfocused || document.activeElement !== pwEl) {
    if (pwEl) pwEl.value = '';
  }
}
function showLogin() {
  show('#app', false); show('#login', true);
  const form = $('#loginForm');
  if (form) form.reset();
  clearLoginCreds(false);
  $('#loginPw').type = 'password';
  $('#togglePw').textContent = 'Show';
  setLoginMode(needsSetup ? 'register' : 'login');
  setTimeout(() => clearLoginCreds(true), 80);
}
window.addEventListener('pageshow', () => {
  if (!user && !$('#login')?.classList.contains('hidden')) clearLoginCreds(true);
});
$('#tabLogin').onclick = () => setLoginMode('login');
$('#tabReg').onclick = () => setLoginMode('register');
const emailInput = $('#loginForm input[name="email"]');
if (emailInput) emailInput.addEventListener('input', () => { if (otpSent) resetOtpState(); });
const loginPwInput = $('#loginPw');
if (loginPwInput) loginPwInput.addEventListener('input', () => {
  if (loginMode === 'register') updatePwHint(loginPwInput, $('#pwRuleHint'));
});
$('#togglePw').onclick = () => {
  const pw = $('#loginPw');
  const showPw = pw.type === 'password';
  pw.type = showPw ? 'text' : 'password';
  $('#togglePw').textContent = showPw ? 'Hide' : 'Show';
};
async function sendOtpRequest(fromResend = false) {
  $('#loginErr').textContent = '';
  const btn = $('#loginBtn');
  const resendBtn = $('#resendOtp');
  const prevBtnText = btn.textContent;
  btn.disabled = true;
  if (fromResend && resendBtn) {
    resendBtn.disabled = true;
    resendBtn.innerHTML = `${spin(true)} Sending...`;
  } else {
    btn.innerHTML = `${spin()} Sending verification code...`;
  }
  try {
    const body = Object.fromEntries(new FormData($('#loginForm')));
    if (!isValidEmail(body.email)) throw new Error('Enter a valid email address (e.g. name@gmail.com)');
    if (!isValidPhone(body.shopPhone)) throw new Error('Shop phone number must be exactly 10 digits');
    const pwMsg = passwordError(body.password);
    if (pwMsg) throw new Error(pwMsg);
    const d = await api('/auth/send-otp', { method: 'POST', body });
    otpSent = true;
    show('#otpBox', true);
    $('#otpInput').required = true;
    $('#otpInput').focus();
    $('#otpInfo').textContent = d.delivered
      ? `Verification code sent to ${d.target}.`
      : `Demo mode (add Brevo/SMTP in .env for real email): code is ${d.previewCode}`;
    btn.textContent = 'Verify & Create Shop';
    startResendTimer(60);
  } catch (x) {
    btn.textContent = otpSent ? 'Verify & Create Shop' : prevBtnText;
    if (fromResend && resendBtn && !resendTimer) { resendBtn.disabled = false; resendBtn.textContent = 'Resend'; }
    throw x;
  } finally {
    btn.disabled = false;
  }
}
$('#resendOtp').onclick = async () => {
  try { await sendOtpRequest(true); } catch (x) { $('#loginErr').textContent = x.message; }
};
$('#loginForm').onsubmit = async (e) => {
  e.preventDefault(); $('#loginErr').textContent = '';
  const btn = $('#loginBtn');
  try {
    if (loginMode === 'register' && !otpSent) {
      await sendOtpRequest(false);
      return;
    }
    const body = Object.fromEntries(new FormData(e.target));
    if (!isValidEmail(body.email)) throw new Error('Enter a valid email address (e.g. name@gmail.com)');
    if (loginMode === 'register') {
      if (!isValidPhone(body.shopPhone)) throw new Error('Shop phone number must be exactly 10 digits');
      const pwMsg = passwordError(body.password);
      if (pwMsg) throw new Error(pwMsg);
      if (!/^\d{6}$/.test(String(body.otp || '').trim())) throw new Error('Verification code must be 6 digits');
    }
    btn.disabled = true;
    btn.innerHTML = loginMode === 'register'
      ? `${spin()} Verifying & creating shop...`
      : `${spin()} Signing in...`;
    const endpoint = loginMode === 'register' ? '/auth/register-shop' : '/auth/login';
    const d = await api(endpoint, { method: 'POST', body });
    user = d.user; needsSetup = false; otpSent = false; stopResendTimer();
    if (d.shop) cfg.shop = d.shop;
    if (d.address !== undefined) cfg.address = d.address;
    if (d.phone !== undefined) cfg.phone = d.phone;
    document.title = `${cfg.shop} — ${cfg.appName || 'NexaBill'}`;
    resetBillTabs();
    e.target.reset(); startApp();
  } catch (x) {
    $('#loginErr').textContent = x.message;
  } finally {
    btn.disabled = false;
    btn.textContent = loginMode === 'register' ? (otpSent ? 'Verify & Create Shop' : 'Send email code') : 'Login';
  }
};
$('#logout').onclick = async () => { await api('/auth/logout', { method: 'POST' }); user = null; aiMessages = []; aiStatusInfo = null; setAuthHint(false); getCache.clear(); resetBillTabs(); showLogin(); };

function startApp() {
  setAuthHint(true);
  getCache.clear();
  show('#login', false); show('#app', true);
  $('#shopName').textContent = cfg.shop;
  const isAdmin = user.role === 'admin';
  const who = $('#who');
  who.className = `user-pill role-${isAdmin ? 'admin' : 'staff'}`;
  who.innerHTML = `<span>${esc(user.name)}</span><span class="role-badge ${isAdmin ? 'admin' : 'staff'}">${esc(user.role.toUpperCase())}</span>`;
  show('#navStaff', isAdmin);
  show('#navBuying', isAdmin);
  show('#navPurchases', isAdmin);
  show('#navSuppliers', isAdmin);
  show('#navExpenses', isAdmin);
  show('#navStockLog', isAdmin);
  if (!location.hash) location.hash = '#/';
  route();
  // Warm products list in the background so switching to New bill / Products is instant
  api('/products').catch(() => { });
}
const routes = {
  '/': dashboard, '/billing': billing, '/products': products, '/bills': bills,
  '/customers': customers, '/buying': buying, '/purchases': purchases,
  '/suppliers': suppliers, '/expenses': expenses, '/stock-log': stockLog, '/staff': staff,
  '/ai': aiCopilot, '/support': support
};
function routeHasCache(path) {
  const map = {
    '/': ['/reports/summary'], '/billing': ['/products'], '/buying': ['/products'],
    '/products': ['/products', '/products?search='], '/bills': ['/bills?'],
    '/purchases': ['/purchases?'], '/customers': ['/customers?search='],
    '/suppliers': ['/suppliers?search='], '/expenses': ['/expenses?'],
    '/stock-log': ['/stock-logs?search='], '/staff': ['/users'], '/ai': ['/ai/status'], '/support': ['/support'],
  };
  return (map[path] || []).some((k) => getCache.has(k));
}
async function route() {
  if (!user) return;
  const path = location.hash.slice(1) || '/';
  document.querySelectorAll('.side a').forEach((a) => a.classList.toggle('active', a.getAttribute('href') === '#' + path));
  const v = $('#view');
  const cached = routeHasCache(path);
  if (!cached) showLoader('Loading...');
  try { await (routes[path] || dashboard)(v); } catch (e) { v.innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  finally { if (!cached) hideLoader(); }
}
window.onhashchange = route;

/* ---------- dashboard ---------- */
async function dashboard(v, forceRefresh = false) {
  const isAdmin = user.role === 'admin';
  const renderDash = (d) => {
    const max = Math.max(...d.days.map((x) => x.total), 1);
    const weekTotal = d.days.reduce((s, x) => s + x.total, 0);
    const yest = d.yesterday.total;
    let trend = `<span class="mute">Yesterday: ${money(yest)}</span>`;
    if (yest > 0) {
      const pct = Math.round(((d.today.total - yest) / yest) * 100);
      trend = `<span class="badge ${pct >= 0 ? 'up' : 'down'}">${pct >= 0 ? '+' : ''}${pct}% vs yesterday</span>`;
    }
    const stat = (l, val, sub = '', warn = false) =>
      `<div class="card stat ${warn ? 'warn' : ''}"><span class="mute">${l}</span><b>${val}</b>${sub ? `<small>${sub}</small>` : ''}</div>`;

    let payMode = 'today';
    const drawPayments = () => {
      const rows = payMode === 'today' ? d.paymentsToday : d.paymentsMonth;
      const sum = rows.reduce((s, x) => s + x.total, 0);
      const label = { cash: 'Cash', upi: 'UPI', card: 'Card', credit: 'Credit (Udhaar)' };
      $('#payBody').innerHTML = sum > 0 ? rows.map((r) => {
        const pct = Math.round((r.total / sum) * 100);
        return `<div class="pay-row"><div class="line" style="padding:0"><span>${label[r.mode] || esc(r.mode)} <span class="mute">(${r.count})</span></span><b>${money(r.total)} · ${pct}%</b></div>
        <div class="meter"><div class="meter-fill" style="width:${pct}%"></div></div></div>`;
      }).join('') : `<p class="mute">No bills ${payMode === 'today' ? 'today' : 'this month'} yet.</p>`;
    };

    let prodMode = 'today';
    const drawProductSales = () => {
      const ps = (prodMode === 'today' ? d.productSalesToday : d.productSalesMonth) || { high: [], low: [] };
      const periodLabel = prodMode === 'today' ? 'today' : 'this month';
      const renderRows = (rows, emptyMsg, isHigh) => rows.length ? rows.map((p, i) => `
      <div class="line" style="padding:5px 0">
        <span><span class="mute">#${i + 1}</span> ${esc(p.name)}</span>
        <span><b class="${p.qty <= 0 ? 'warn-text' : (isHigh ? 'up-text' : '')}">${p.qty} ${esc(p.unit || 'sold')}</b> <span class="mute">(${money(p.revenue)})</span></span>
      </div>`).join('') : `<p class="mute" style="margin:4px 0 0">${emptyMsg}</p>`;

      $('#prodSalesBody').innerHTML = `
      <div style="margin-bottom:12px">
        <div class="line" style="padding:0 0 4px"><span class="badge up">High Selling (${periodLabel})</span><small class="mute">Most sold</small></div>
        ${renderRows((ps.high || []).slice(0, 3), `No sales ${periodLabel} yet.`, true)}
      </div>
      <div style="border-top:1px dashed var(--line);padding-top:10px">
        <div class="line" style="padding:0 0 4px"><span class="badge warn">Low Selling (${periodLabel})</span><small class="mute">Least / unsold</small></div>
        ${renderRows((ps.low || []).slice(0, 3), 'No products added yet.', false)}
      </div>`;
    };

    v.innerHTML = `<div class="row"><h1>Dashboard</h1>
      <div class="dash-actions">
        <button id="goBill">+ New bill</button>
        ${isAdmin ? '<button class="ghost" id="goBuy">+ Buy stock</button>' : ''}
        <button class="ghost" id="goProd">Products</button>
        ${isAdmin ? '<button class="ghost" id="dashExport">Export CSV</button>' : ''}
        <button class="ghost" id="dashRefresh">Refresh</button>
      </div></div>
    <div class="cards">
      ${stat("Today's sales", money(d.today.total), trend)}
      ${stat('Bills today', d.today.count, `Avg bill: ${money(d.today.avg)}${d.today.gst ? ` · GST: ${money(d.today.gst)}` : ''}`)}
      ${stat('This month', money(d.month.total), `${d.month.count} bills · GST: ${money(d.month.gstOut)}`)}
      ${isAdmin ? stat('Est. profit (month)', money(d.month.profit), `After cost, GST & expenses`) : ''}
      ${isAdmin ? stat('Purchases (month)', money(d.purchasesMonth.total), `Today: ${money(d.purchasesToday.total)} (${d.purchasesToday.count})`) : ''}
      ${isAdmin ? stat('Expenses (month)', money(d.expensesMonth.total), `Today: ${money(d.expensesToday.total)} (${d.expensesToday.count})`) : ''}
      ${stat('Customer Udhaar', money(d.udhaarTotal), `<a href="#/customers">Manage credits</a>`, d.udhaarTotal > 0)}
      ${isAdmin ? stat('Supplier due', money(d.supplierDueTotal), `<a href="#/suppliers">Manage dues</a>`, d.supplierDueTotal > 0) : ''}
      ${stat('Low stock items', d.lowStockCount, `${d.outOfStockCount} out of stock · ${d.productCount} total`, d.lowStockCount > 0)}
      ${isAdmin ? stat('Stock value (cost)', money(d.stockValue), `Retail value: ${money(d.retailValue)}`) : stat('Out of stock', d.outOfStockCount, `Out of ${d.productCount} products`, d.outOfStockCount > 0)}
    </div>
    <div class="grid2">
      <section class="card">
        <div class="card-head"><h3>Sales, last 7 days</h3><small class="mute">Total: <b>${money(weekTotal)}</b> · Avg/day: <b>${money(weekTotal / 7)}</b></small></div>
        <div class="bars">${d.days.map((x, idx) => {
      const isToday = idx === d.days.length - 1;
      return `<div class="bar-col" title="${x.date}: ${money(x.total)} (${x.count} bills)">
            <span class="bar-val">${x.total ? '₹' + Math.round(x.total).toLocaleString('en-IN') : ''}</span>
            <div class="bar-track"><div class="bar ${isToday ? 'today' : ''}" style="height:${x.total ? Math.max(4, (x.total / max) * 100) : 0}%"></div></div>
            <small>${isToday ? '<b>Today</b>' : `${x.date.slice(8)}/${x.date.slice(5, 7)}`}</small></div>`;
    }).join('')}</div></section>
      <section class="card">
        <div class="card-head"><h3>Payment modes</h3>
          <div class="seg"><button type="button" data-pm="today" class="active">Today</button><button type="button" data-pm="month">Month</button></div></div>
        <div id="payBody"></div></section>
    </div>
    <div class="grid2-eq">
      <section class="card">
        <div class="card-head"><h3>Top sellers</h3>
          <div class="seg"><button type="button" data-ps="today" class="active">Today</button><button type="button" data-ps="month">Month</button></div></div>
        <div id="prodSalesBody"></div></section>
      <section class="card">
        <div class="card-head"><h3>Running low</h3>${d.lowStockCount ? `<a href="#/products" class="mute" style="font-size:12px">View all (${d.lowStockCount})</a>` : ''}</div>
        <div id="lowList">${d.lowStock.length ? d.lowStock.map((p) => `<div class="line" style="align-items:center">
          <span>${esc(p.name)} <small class="mute">(min ${p.lowStockLimit} ${esc(p.unit)})</small></span>
          <span class="actions"><b class="${p.stock <= 0 ? 'err' : 'warn-text'}">${p.stock} ${esc(p.unit)} left</b>${isAdmin ? `<button class="ghost" data-restock="${p.id}">+ Restock</button>` : ''}</span></div>`).join('')
        : '<p class="mute">All items have enough stock.</p>'}</div></section>
    </div>
    <section class="card">
      <div class="card-head"><h3>Recent bills ${isAdmin ? '(Sell & Buy)' : '(Sell)'}</h3><div><a href="#/bills" class="mute" style="font-size:12px">Sell bills</a>${isAdmin ? ' · <a href="#/purchases" class="mute" style="font-size:12px">Buy bills</a>' : ''}</div></div>
      <div id="recentBox"></div></section>`;

    const recentTx = [
      ...d.recentBills.map((b) => ({ kind: 'sell', no: b.billNo, date: b.date, ts: b.ts || '', party: b.customerName || 'Walk-in', by: b.cashier, mode: b.paymentMode, total: b.total, raw: b })),
      ...(isAdmin ? (d.recentPurchases || []).map((p) => ({ kind: 'buy', no: p.purchaseNo, date: p.date, ts: p.ts || '', party: p.supplierName || 'Supplier', by: p.buyer, mode: p.paymentMode, total: p.total, raw: p })) : []),
    ].sort((a, b) => b.ts.localeCompare(a.ts)).slice(0, 8);

    $('#recentBox').innerHTML = recentTx.length ? `<div class="scroll"><table><thead><tr><th>Type</th><th>Bill no</th><th>Date</th><th>Customer / Supplier</th><th>By</th><th>Mode</th><th class="r">Total</th><th></th></tr></thead><tbody>
    ${recentTx.map((x, i) => `<tr><td><span class="badge ${x.kind === 'sell' ? 'up' : 'warn'}">${x.kind.toUpperCase()}</span></td>
      <td><b>${esc(x.no)}</b></td><td>${esc(x.date)}</td><td>${esc(x.party)}</td><td class="mute">${esc(x.by)}</td>
      <td><span class="badge">${esc(x.mode.toUpperCase())}</span></td><td class="r"><b>${money(x.total)}</b></td>
      <td class="r"><button class="ghost" data-tx="${i}">View / print</button></td></tr>`).join('')}
  </tbody></table></div>` : '<p class="mute">No bills yet.</p>';

    $('#goBill').onclick = () => (location.hash = '#/billing');
    if ($('#goBuy')) $('#goBuy').onclick = () => (location.hash = '#/buying');
    $('#goProd').onclick = () => (location.hash = '#/products');
    if ($('#dashExport')) $('#dashExport').onclick = safe(() => downloadExport('all'));
    $('#dashRefresh').onclick = safe(() => dashboard(v, true));
    document.querySelectorAll('[data-pm]').forEach((btn) => {
      btn.onclick = () => {
        payMode = btn.dataset.pm;
        document.querySelectorAll('[data-pm]').forEach((b) => b.classList.toggle('active', b === btn));
        drawPayments();
        v.querySelectorAll('[data-ps]').forEach((btn) => {
          btn.onclick = () => {
            prodMode = btn.dataset.ps;
            v.querySelectorAll('[data-ps]').forEach((b) => b.classList.toggle('active', b === btn));
            drawProductSales();
          };
        });
        drawProductSales();
      };
    });
    drawPayments();
    v.querySelectorAll('[data-ps]').forEach((btn) => {
      btn.onclick = () => {
        prodMode = btn.dataset.ps;
        v.querySelectorAll('[data-ps]').forEach((b) => b.classList.toggle('active', b === btn));
        drawProductSales();
      };
    });
    drawProductSales();
    $('#lowList').onclick = safe(async (e) => {
      const b = e.target.closest('[data-restock]');
      if (!b || !isAdmin) return;
      const p = d.lowStock.find((x) => x.id == b.dataset.restock);
      const n = Number(prompt(`How many ${p.unit} to add to "${p.name}"?`));
      if (n > 0) { await api(`/products/${p.id}/restock`, { method: 'POST', body: { qty: n } }); await dashboard(v, true); }
    });
    v.querySelectorAll('[data-tx]').forEach((b) => {
      b.onclick = () => {
        const tx = recentTx[b.dataset.tx];
        tx.kind === 'sell' ? invoice(tx.raw) : purchaseInvoice(tx.raw);
      };
    });
  };
  const cachedDash = !forceRefresh && getCache.get('/reports/summary');
  if (cachedDash) {
    renderDash(cachedDash);
    bgRefresh('/reports/summary', '#/', renderDash);
  } else {
    renderDash(await api('/reports/summary'));
  }
}

/* ---------- products ---------- */
const FIELDS = [['name', 'Name', 'text'], ['sku', 'Barcode / item code', 'text'], ['price', 'Selling price (₹)', 'number'], ['costPrice', 'Cost price (₹)', 'number'],
['stock', 'Stock', 'number'], ['unit', 'Unit (pcs, kg, ltr)', 'text'], ['gstPercent', 'GST %', 'number'], ['lowStockLimit', 'Low stock alert at', 'number']];

const CSV_ALIASES = {
  name: ['name', 'product', 'productname', 'item', 'itemname', 'title'],
  sku: ['sku', 'barcode', 'code', 'itemcode', 'productcode'],
  price: ['price', 'sell', 'sellrs', 'selling', 'sellingprice', 'sellprice', 'sale', 'saleprice', 'mrp', 'rate', 'sp'],
  costPrice: ['costprice', 'cost', 'costrs', 'buy', 'buyprice', 'purchaseprice', 'cp', 'buyingprice'],
  stock: ['stock', 'qty', 'quantity', 'openingstock', 'count'],
  unit: ['unit', 'uom', 'units'],
  gstPercent: ['gstpercent', 'gst', 'gstrate', 'tax', 'taxpercent'],
  lowStockLimit: ['lowstocklimit', 'lowstock', 'lowalert', 'alert', 'minstock', 'lowstockalertat'],
};

function parseCsv(text) {
  const src = String(text || '').replace(/^\uFEFF/, '');
  const rows = [];
  let row = [], val = '', inQ = false;
  for (let i = 0; i < src.length; i += 1) {
    const ch = src[i], nx = src[i + 1];
    if (inQ) {
      if (ch === '"' && nx === '"') { val += '"'; i += 1; }
      else if (ch === '"') inQ = false;
      else val += ch;
    } else if (ch === '"') inQ = true;
    else if (ch === ',') { row.push(val.trim()); val = ''; }
    else if (ch === '\n' || ch === '\r') {
      if (ch === '\r' && nx === '\n') i += 1;
      row.push(val.trim());
      if (row.some((c) => c !== '')) rows.push(row);
      row = []; val = '';
    } else val += ch;
  }
  row.push(val.trim());
  if (row.some((c) => c !== '')) rows.push(row);
  return rows;
}

function mapCsvRows(csvRows, existingCount = 0) {
  if (!csvRows.length) return [];
  const norm = (s) => String(s || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  const hdrs = csvRows[0].map((h) => {
    const nh = norm(h);
    return Object.keys(CSV_ALIASES).find((k) => CSV_ALIASES[k].includes(nh)) || null;
  });
  const hasHeader = hdrs.some(Boolean);
  const start = hasHeader ? 1 : 0;
  const fallbackOrder = ['name', 'sku', 'price', 'costPrice', 'stock', 'unit', 'gstPercent', 'lowStockLimit'];
  return csvRows.slice(start).map((cols) => {
    const r = { name: '', sku: '', price: '', costPrice: '0', stock: '0', unit: 'pcs', gstPercent: '0', lowStockLimit: '5' };
    cols.forEach((v, cIdx) => {
      const k = hasHeader ? hdrs[cIdx] : fallbackOrder[cIdx];
      if (k && v !== '') r[k] = v;
    });
    return r;
  });
}

async function products(v) {
  const isAdmin = user.role === 'admin';
  let list = [];
  v.innerHTML = `<div class="row"><h1>Products ${isAdmin ? '' : '<span class="badge">View only</span>'}</h1>
      ${isAdmin ? `<div class="dash-actions"><input id="csvFile" type="file" accept=".csv,text/csv" class="hidden">
        <button type="button" class="ghost" id="csvBtn">Bulk Upload (CSV)</button>
        <button type="button" class="ghost" id="gridBtn">Quick Bulk Grid</button>
        <button id="addBtn">Add product</button></div>` : ''}</div>
    <div id="formBox"></div>
    <input id="q" placeholder="Search by product name or code..." style="margin-bottom:12px">
    <div class="card scroll"><table><thead><tr><th>Name</th><th>Code</th><th class="r">Price</th><th class="r">GST</th><th class="r">Stock</th>${isAdmin ? '<th></th>' : ''}</tr></thead><tbody id="rows"></tbody></table></div>`;

  const draw = () => {
    $('#rows').innerHTML = list.length ? list.map((p) => `<tr><td>${esc(p.name)}</td><td class="mute">${esc(p.sku)}</td>
      <td class="r">${money(p.price)}</td><td class="r">${p.gstPercent}%</td>
      <td class="r ${p.stock <= p.lowStockLimit ? 'warn-text' : ''}">${p.stock} ${esc(p.unit)}</td>
      ${isAdmin ? `<td class="r actions"><button class="ghost" data-act="stock" data-id="${p.id}">Add stock</button>
        <button class="ghost" data-act="edit" data-id="${p.id}">Edit</button>
        <button class="danger" data-act="del" data-id="${p.id}">Delete</button></td>` : ''}</tr>`).join('')
      : `<tr><td colspan="${isAdmin ? 6 : 5}" class="mute">${isAdmin ? 'No products yet. Click "Add product" or "Bulk Upload (CSV)" to start.' : 'No products yet.'}</td></tr>`;
  };
  const load = async () => {
    const path = '/products?search=' + encodeURIComponent($('#q').value);
    const cached = getCache.get(path) || (!$('#q').value ? getCache.get('/products') : null);
    if (cached) {
      list = cached; draw();
      bgRefresh(path, '#/products', (fresh) => { if (!$('#formBox').innerHTML) { list = fresh; draw(); } });
    } else {
      list = await api(path); draw();
    }
  };

  function blankBulkRow() {
    return { name: '', sku: '', price: '', costPrice: '0', stock: '0', unit: 'pcs', gstPercent: '0', lowStockLimit: '5' };
  }

  function renderBulkEditor(initialRows, title) {
    if (!isAdmin) return;
    const BULK_COLS = ['name', 'sku', 'price', 'costPrice', 'stock', 'unit', 'gstPercent', 'lowStockLimit'];
    let bulkRows = initialRows.length ? initialRows : Array.from({ length: 5 }, () => blankBulkRow());
    const focusCell = (rIdx, colKey) => {
      const target = $(`#bulkBody input[data-i="${rIdx}"][data-f="${colKey}"]`);
      if (target) { target.focus(); if (target.select) target.select(); }
    };
    const drawBulk = (focusTarget = null) => {
      $('#formBox').innerHTML = `<form class="card" id="bulkForm" novalidate>
        <div class="row" style="margin-bottom:8px">
          <div><h3 style="margin:0">${esc(title)}</h3>
          <span class="mute" style="font-size:12px">Use <b>↑ ↓ ← →</b> or <b>Enter</b> to jump fast across cells (<b>Ctrl+Enter</b> to save). Missing optional columns auto-fill defaults.</span></div>
        </div>
        <div class="scroll"><table class="bulk-table"><thead><tr>
          <th>#</th><th>Name *</th><th>Code</th><th>Sell ₹ *</th><th>Cost ₹ *</th><th>Stock *</th><th>Unit *</th><th>GST % *</th><th>Low Alert *</th><th></th>
        </tr></thead><tbody id="bulkBody">
          ${bulkRows.map((r, i) => {
        const badName = !String(r.name || '').trim();
        const badPrice = r.price === '' || Number(r.price) < 0 || Number.isNaN(Number(r.price));
        return `<tr><td class="mute">${i + 1}</td>
              <td><input data-i="${i}" data-f="name" class="${badName ? 'bad' : ''}" value="${esc(r.name)}"></td>
              <td><input data-i="${i}" data-f="sku" value="${esc(r.sku)}"></td>
              <td><input data-i="${i}" data-f="price" type="number" min="0" step="any" class="${badPrice ? 'bad' : ''}" value="${esc(r.price)}"></td>
              <td><input data-i="${i}" data-f="costPrice" type="number" min="0" step="any" value="${esc(r.costPrice)}"></td>
              <td><input data-i="${i}" data-f="stock" type="number" min="0" step="any" value="${esc(r.stock)}"></td>
              <td><input data-i="${i}" data-f="unit" value="${esc(r.unit)}"></td>
              <td><input data-i="${i}" data-f="gstPercent" type="number" min="0" max="100" step="any" value="${esc(r.gstPercent)}"></td>
              <td><input data-i="${i}" data-f="lowStockLimit" type="number" min="0" step="any" value="${esc(r.lowStockLimit)}"></td>
              <td><button type="button" class="ghost" data-rm="${i}">✕</button></td></tr>`;
      }).join('')}
        </tbody></table></div>
        <p id="bulkErr" class="err"></p>
        <div class="row" style="margin:10px 0 0">
          <button type="button" class="ghost" id="add5Rows">+ Add 5 rows</button>
          <div class="row" style="margin:0;gap:8px">
            <button type="button" class="ghost" id="bulkCancel">Cancel</button>
            <button type="submit">Save All Products (<span id="bulkCnt">${bulkRows.length}</span>)</button>
          </div>
        </div></form>`;

      $('#bulkCancel').onclick = () => ($('#formBox').innerHTML = '');
      $('#add5Rows').onclick = () => {
        const firstNew = bulkRows.length;
        for (let k = 0; k < 5; k += 1) bulkRows.push(blankBulkRow());
        drawBulk({ r: firstNew, f: 'name' });
      };
      $('#bulkBody').oninput = (e) => {
        const inp = e.target;
        const idx = Number(inp.dataset.i), f = inp.dataset.f;
        if (!f || Number.isNaN(idx)) return;
        bulkRows[idx][f] = inp.value;
        if (f === 'name' || f === 'price') {
          const invalid = f === 'price'
            ? (inp.value === '' || Number(inp.value) < 0 || Number.isNaN(Number(inp.value)))
            : !inp.value.trim();
          inp.classList.toggle('bad', invalid);
        }
      };
      $('#bulkBody').onkeydown = (e) => {
        const inp = e.target;
        if (!inp || inp.tagName !== 'INPUT') return;
        const rIdx = Number(inp.dataset.i);
        const colKey = inp.dataset.f;
        const cIdx = BULK_COLS.indexOf(colKey);
        if (Number.isNaN(rIdx) || cIdx < 0) return;

        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
          e.preventDefault();
          $('#bulkForm').requestSubmit();
          return;
        }
        const isNum = inp.type === 'number';
        const atStart = isNum || (inp.selectionStart === 0 && inp.selectionEnd === 0);
        const atEnd = isNum || (inp.selectionStart === (inp.value || '').length);

        if (e.key === 'Enter') {
          e.preventDefault();
          if (cIdx < BULK_COLS.length - 1) {
            focusCell(rIdx, BULK_COLS[cIdx + 1]);
          } else if (rIdx < bulkRows.length - 1) {
            focusCell(rIdx + 1, BULK_COLS[0]);
          } else {
            bulkRows.push(blankBulkRow());
            drawBulk({ r: rIdx + 1, f: BULK_COLS[0] });
          }
          return;
        }
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (rIdx < bulkRows.length - 1) focusCell(rIdx + 1, colKey);
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          if (rIdx > 0) focusCell(rIdx - 1, colKey);
          return;
        }
        if (e.key === 'ArrowRight' && atEnd) {
          e.preventDefault();
          if (cIdx < BULK_COLS.length - 1) focusCell(rIdx, BULK_COLS[cIdx + 1]);
          else if (rIdx < bulkRows.length - 1) focusCell(rIdx + 1, BULK_COLS[0]);
          return;
        }
        if (e.key === 'ArrowLeft' && atStart) {
          e.preventDefault();
          if (cIdx > 0) focusCell(rIdx, BULK_COLS[cIdx - 1]);
          else if (rIdx > 0) focusCell(rIdx - 1, BULK_COLS[BULK_COLS.length - 1]);
        }
      };
      $('#bulkBody').onclick = (e) => {
        const b = e.target.closest('[data-rm]');
        if (!b || bulkRows.length <= 1) return;
        bulkRows.splice(Number(b.dataset.rm), 1);
        drawBulk();
      };
      $('#bulkForm').onsubmit = safe(async (e) => {
        e.preventDefault();
        $('#bulkErr').textContent = '';
        const nonEmpty = bulkRows.filter((r) => String(r.name || '').trim() || String(r.price || '').trim());
        if (!nonEmpty.length) { $('#bulkErr').textContent = 'Enter at least one product'; return; }
        for (let idx = 0; idx < nonEmpty.length; idx += 1) {
          const r = nonEmpty[idx];
          if (!String(r.name || '').trim()) { $('#bulkErr').textContent = `Row ${idx + 1}: Product name is required`; return; }
          if (r.price === '' || Number(r.price) < 0 || Number.isNaN(Number(r.price))) { $('#bulkErr').textContent = `Row ${idx + 1}: Valid selling price is required`; return; }
        }
        const res = await api('/products/bulk', { method: 'POST', body: { items: nonEmpty }, loader: `Importing ${nonEmpty.length} products...` });
        $('#formBox').innerHTML = '';
        await load();
        alert(`Added ${res.count} products!`);
      });
      if (focusTarget) focusCell(focusTarget.r, focusTarget.f);
    };
    drawBulk({ r: 0, f: 'name' });
  }

  function form(p) {
    if (!isAdmin) return;
    $('#formBox').innerHTML = `<form class="card" id="pf"><h3>${p.id ? 'Edit product' : 'New product'}</h3>
      <div class="form-grid">${FIELDS.map(([k, l, t]) => `<div><label>${l} *</label><input name="${k}" type="${t}" step="any" ${t === 'number' ? 'min="0"' : ''} ${k === 'gstPercent' ? 'max="100"' : ''} required value="${esc(p[k] ?? '')}"></div>`).join('')}</div>
      <div class="row" style="justify-content:flex-end;margin:12px 0 0"><button type="button" class="ghost" id="cancel">Cancel</button><button>Save product</button></div></form>`;
    $('#cancel').onclick = () => ($('#formBox').innerHTML = '');
    $('#pf').onsubmit = safe(async (e) => {
      e.preventDefault();
      await api(p.id ? `/products/${p.id}` : '/products', { method: p.id ? 'PUT' : 'POST', body: Object.fromEntries(new FormData(e.target)) });
      $('#formBox').innerHTML = ''; await load();
    });
  }
  if (isAdmin) {
    $('#addBtn').onclick = () => form({ costPrice: 0, stock: 0, unit: 'pcs', gstPercent: 0, lowStockLimit: 5 });
    $('#gridBtn').onclick = () => renderBulkEditor(Array.from({ length: 5 }, () => blankBulkRow()), 'Quick Bulk Product Grid');
    $('#csvBtn').onclick = () => $('#csvFile').click();
    $('#csvFile').onchange = async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      const text = await f.text();
      const parsed = mapCsvRows(parseCsv(text), list.length);
      e.target.value = '';
      if (!parsed.length) { alert('No rows found in CSV file.'); return; }
      renderBulkEditor(parsed, `CSV Preview (${f.name} — ${parsed.length} rows)`);
    };
    $('#rows').onclick = safe(async (e) => {
      const b = e.target.closest('button'); if (!b) return;
      const p = list.find((x) => x.id == b.dataset.id);
      if (b.dataset.act === 'edit') form(p);
      if (b.dataset.act === 'stock') {
        const n = Number(prompt(`How many ${p.unit} to add to "${p.name}"?`));
        if (n > 0) { await api(`/products/${p.id}/restock`, { method: 'POST', body: { qty: n } }); await load(); }
      }
      if (b.dataset.act === 'del' && confirm(`Delete "${p.name}"? Old bills will stay safe.`)) { await api(`/products/${p.id}`, { method: 'DELETE' }); await load(); }
    });
  }
  let t; $('#q').oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); };
  await load();
}

/* ---------- keyboard billing & printer sizing ---------- */
const PAPER_CFG = {
  '58mm': { label: '58mm (Small Thermal)', pageCss: '@page { size: 58mm auto; margin: 2mm; }' },
  '80mm': { label: '80mm (POS Thermal)', pageCss: '@page { size: 80mm auto; margin: 3mm; }' },
  a5: { label: 'A5 (Medium)', pageCss: '@page { size: A5 portrait; margin: 8mm; }' },
  a4: { label: 'A4 (Big Printer)', pageCss: '@page { size: A4 portrait; margin: 10mm; }' },
};
const getPaperSize = () => (PAPER_CFG[localStorage.getItem('nb_paper')] ? localStorage.getItem('nb_paper') : '80mm');
const applyPaperSize = (sz) => {
  const key = PAPER_CFG[sz] ? sz : '80mm';
  localStorage.setItem('nb_paper', key);
  const st = $('#printPageStyle');
  if (st) st.textContent = PAPER_CFG[key].pageCss;
  const inv = $('.invoice');
  if (inv) {
    Object.keys(PAPER_CFG).forEach((k) => inv.classList.remove('paper-' + k));
    inv.classList.add('paper-' + key);
  }
  return key;
};
const getAutoPrint = () => localStorage.getItem('nb_autoprint') === '1';
const setAutoPrint = (on) => localStorage.setItem('nb_autoprint', on ? '1' : '0');
const paperOptionsHtml = (cur = getPaperSize()) => Object.entries(PAPER_CFG)
  .map(([k, v]) => `<option value="${k}" ${k === cur ? 'selected' : ''}>${esc(v.label)}</option>`).join('');

function bindPrinterToolbar(root, { paperSel = '#pPaper', autoSel = '#pAuto' } = {}) {
  const ps = $(paperSel, root), ap = $(autoSel, root);
  applyPaperSize(getPaperSize());
  if (ps) ps.onchange = () => applyPaperSize(ps.value);
  if (ap) ap.onchange = () => setAutoPrint(ap.checked);
}

function attachPosKeyboard({ q, resultsEl, formEl, getMatches, findExact, onAdd, hasCart, defaultFocusEl }) {
  let selIdx = -1;
  const syncHighlight = () => {
    const picks = resultsEl.querySelectorAll('.pick');
    if (selIdx >= picks.length) selIdx = picks.length - 1;
    picks.forEach((el, i) => el.classList.toggle('kbd-sel', i === selIdx));
    if (selIdx >= 0 && picks[selIdx]) picks[selIdx].scrollIntoView({ block: 'nearest' });
  };
  const focusField = (el) => {
    if (!el) return;
    el.focus();
    if (el.select && el.tagName === 'INPUT') el.select();
  };
  const getFields = () => Array.from(formEl.querySelectorAll('input:not([type="hidden"]):not(:disabled), select:not(:disabled)'))
    .filter((el) => el.offsetParent !== null);

  q.addEventListener('input', () => { selIdx = -1; });
  q.addEventListener('keydown', (e) => {
    const picks = resultsEl.querySelectorAll('.pick');
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (picks.length) { selIdx = Math.min(picks.length - 1, selIdx + 1); syncHighlight(); }
      else if (hasCart()) focusField(getFields()[0] || defaultFocusEl());
      return;
    }
    if (e.key === 'ArrowUp') {
      if (picks.length) { e.preventDefault(); selIdx = Math.max(0, selIdx - 1); syncHighlight(); }
      return;
    }
    if (e.key === 'ArrowRight' && q.selectionStart === q.value.length && hasCart()) {
      e.preventDefault();
      focusField(getFields()[0] || defaultFocusEl());
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      const m = getMatches();
      const hit = findExact(q.value.trim().toLowerCase(), m) || (selIdx >= 0 ? m[selIdx] : null) || (m.length === 1 ? m[0] : null) || (m.length ? m[0] : null);
      if (hit) { onAdd(hit); selIdx = -1; }
      else if (!q.value.trim() && hasCart()) focusField(defaultFocusEl() || getFields()[0]);
    }
  });

  formEl.addEventListener('keydown', (e) => {
    const el = e.target;
    if (!el || !['INPUT', 'SELECT'].includes(el.tagName)) return;
    const fields = getFields();
    const idx = fields.indexOf(el);
    if (idx < 0) return;

    const isNum = el.type === 'number';
    const isSel = el.tagName === 'SELECT';
    const atStart = isSel || isNum || (el.selectionStart === 0 && el.selectionEnd === 0);
    const atEnd = isSel || isNum || (el.selectionStart === (el.value || '').length);

    if (e.key === 'Enter') {
      e.preventDefault();
      if (idx < fields.length - 1) focusField(fields[idx + 1]);
      else if (formEl.reportValidity()) formEl.requestSubmit();
      return;
    }
    const goNext = (e.key === 'ArrowRight' && atEnd) || (e.key === 'ArrowDown' && ((!isNum && !isSel) || e.altKey));
    const goPrev = (e.key === 'ArrowLeft' && atStart) || (e.key === 'ArrowUp' && ((!isNum && !isSel) || e.altKey));
    if (goNext && idx < fields.length - 1) {
      e.preventDefault();
      focusField(fields[idx + 1]);
    } else if (goPrev) {
      e.preventDefault();
      if (idx > 0) focusField(fields[idx - 1]);
      else q.focus();
    }
  });
}

/* ---------- billing (multi-tab simultaneous bills) ---------- */
async function billing(v) {
  let all = getCache.get('/products');
  if (!all) all = await api('/products');
  if (!billTabs.length) resetBillTabs();
  const getTab = () => billTabs.find((t) => t.id === activeBillId) || billTabs[0];
  let tab = getTab();
  activeBillId = tab.id;

  v.innerHTML = `<div class="row"><h1>New bill</h1>
      <div class="print-bar" style="margin:0">
        <label class="chk-inline">Printer:<select id="pPaper">${paperOptionsHtml()}</select></label>
        <label class="chk-inline"><input type="checkbox" id="pAuto" ${getAutoPrint() ? 'checked' : ''}> Auto-print on save</label>
      </div></div>
    <div class="bill-tabs" id="billTabs"></div>
    <div class="billing">
      <section class="card"><input id="q" autofocus placeholder="Scan barcode or search item..."><div id="results"><p class="mute">Search an item to add it to the bill.</p></div></section>
      <form id="billForm" class="card"><table><thead><tr><th>Item</th><th class="r">Qty *</th><th class="r">Amount</th><th></th></tr></thead><tbody id="cart"></tbody></table>
        <div class="form-grid" style="margin-top:12px">
          <div><label>Customer name *</label><input id="cn" required></div>
          <div><label>Phone *</label><input id="cp" type="tel" inputmode="numeric" maxlength="10" pattern="[0-9]{10}" required placeholder="10-digit mobile"></div>
          <div><label>Discount (₹) *</label><input id="disc" type="number" min="0" step="any" value="0" required></div>
          <div><label>Payment *</label><select id="mode" required><option value="cash">Cash</option><option value="upi">UPI</option><option value="card">Card</option><option value="credit">Credit (Udhaar)</option></select></div></div>
        <div class="line"><span>Subtotal</span><span id="st"></span></div><div class="line"><span>GST</span><span id="gt"></span></div>
        <div class="line"><span>Discount</span><span id="dt"></span></div><div class="line total"><span>Total</span><span id="tt"></span></div>
        <p id="err" class="err"></p><button id="save" type="submit" style="width:100%" disabled>Save and print bill</button></form></div>`;

  const q = $('#q');
  const syncTabFields = () => {
    tab.customerName = $('#cn').value;
    tab.customerPhone = $('#cp').value;
    tab.discount = $('#disc').value;
    tab.paymentMode = $('#mode').value;
  };
  const loadTabFields = () => {
    tab = getTab();
    activeBillId = tab.id;
    $('#cn').value = tab.customerName;
    $('#cp').value = tab.customerPhone;
    $('#disc').value = tab.discount;
    $('#mode').value = tab.paymentMode;
    $('#err').textContent = '';
    drawTabs(); drawResults(); drawCart();
  };
  const drawTabs = () => {
    $('#billTabs').innerHTML = billTabs.map((t) => `<div class="bill-tab ${t.id === tab.id ? 'active' : ''}" data-tab="${t.id}">
      <span>${esc(t.label)} ${t.cart.length ? `(${t.cart.length})` : ''}</span>
      ${billTabs.length > 1 ? `<button type="button" class="tab-x" data-close="${t.id}" title="Close tab">✕</button>` : ''}
    </div>`).join('') + `<button type="button" class="ghost" id="addBillTab">+ Add bill tab</button>`;
    $('#addBillTab').onclick = () => {
      syncTabFields();
      nextBillTabSeq += 1;
      const nt = { id: nextBillTabSeq, label: `Bill #${nextBillTabSeq}`, cart: [], customerName: '', customerPhone: '', discount: '0', paymentMode: 'cash' };
      billTabs.push(nt); activeBillId = nt.id; loadTabFields(); q.focus();
    };
  };

  const matches = () => { const n = q.value.trim().toLowerCase(); return n ? all.filter((p) => `${p.name} ${p.sku}`.toLowerCase().includes(n)).slice(0, 8) : []; };
  function drawResults() {
    const m = matches();
    $('#results').innerHTML = m.length ? m.map((p) => `<div class="pick" data-id="${p.id}"><span>${esc(p.name)}</span>
      <span class="${p.stock <= p.lowStockLimit ? 'warn-text' : 'mute'}">${money(p.price)} · ${p.stock} ${esc(p.unit)}</span></div>`).join('')
      : q.value.trim() ? `<p class="mute">No item found for "${esc(q.value)}".</p>` : '<p class="mute">Search an item to add it to the bill.</p>';
  }
  function add(p) {
    if (p.stock <= 0) { $('#err').textContent = `${p.name} is out of stock`; return; }
    $('#err').textContent = '';
    const c = tab.cart.find((x) => x.id === p.id);
    c ? (c.qty = Math.min(Number(c.qty || 0) + 1, p.stock)) : tab.cart.push({ ...p, qty: 1 });
    q.value = ''; drawResults(); drawCart(); drawTabs();
  }
  const amounts = () => {
    const rows = tab.cart.filter((x) => x.qty > 0);
    const sub = rows.reduce((s, x) => s + x.price * x.qty, 0), gst = rows.reduce((s, x) => s + x.price * x.qty * x.gstPercent / 100, 0);
    const disc = Math.min(Math.max(Number($('#disc').value) || 0, 0), sub + gst);
    return { rows, sub, gst, disc, total: sub + gst - disc };
  };
  function totals() {
    const a = amounts();
    $('#st').textContent = money(a.sub); $('#gt').textContent = money(a.gst); $('#dt').textContent = a.disc ? '- ' + money(a.disc) : money(0);
    $('#tt').textContent = money(a.total); $('#save').disabled = !a.rows.length;
    tab.cart.forEach((x) => { const c = $(`[data-amt="${x.id}"]`); if (c) c.textContent = money(x.price * x.qty); });
  }
  function drawCart() {
    $('#cart').innerHTML = tab.cart.length ? tab.cart.map((x) => `<tr><td>${esc(x.name)}<div class="mute">${money(x.price)} / ${esc(x.unit)}</div></td>
      <td class="r"><input class="qty" type="number" min="0.001" step="any" max="${x.stock}" value="${x.qty}" data-id="${x.id}" required></td>
      <td class="r" data-amt="${x.id}"></td><td><button type="button" class="ghost" data-rm="${x.id}">✕</button></td></tr>`).join('')
      : '<tr><td colspan="4" class="mute">Bill is empty.</td></tr>';
    totals();
  }

  $('#billTabs').onclick = (e) => {
    const closeBtn = e.target.closest('[data-close]');
    if (closeBtn) {
      const cid = Number(closeBtn.dataset.close);
      if (billTabs.length <= 1) return;
      if (cid === activeBillId) syncTabFields();
      billTabs = billTabs.filter((t) => t.id !== cid);
      if (activeBillId === cid) activeBillId = billTabs[0].id;
      loadTabFields(); return;
    }
    const tabEl = e.target.closest('[data-tab]');
    if (tabEl) {
      const tid = Number(tabEl.dataset.tab);
      if (tid !== activeBillId) { syncTabFields(); activeBillId = tid; loadTabFields(); }
    }
  };

  bindPrinterToolbar(v);
  q.oninput = drawResults;
  attachPosKeyboard({
    q,
    resultsEl: $('#results'),
    formEl: $('#billForm'),
    getMatches: matches,
    findExact: (n) => all.find((p) => p.sku && p.sku.toLowerCase() === n),
    onAdd: add,
    hasCart: () => tab.cart.length > 0,
    defaultFocusEl: () => $('#cn'),
  });
  $('#results').onclick = (e) => { const r = e.target.closest('.pick'); if (r) add(all.find((p) => p.id == r.dataset.id)); };
  $('#cart').oninput = (e) => {
    const c = tab.cart.find((x) => x.id == e.target.dataset.id); if (!c) return;
    c.qty = e.target.value === '' ? '' : Math.max(0, Math.min(Number(e.target.value) || 0, c.stock)); totals();
  };
  $('#cart').onclick = (e) => { const b = e.target.closest('[data-rm]'); if (b) { tab.cart = tab.cart.filter((x) => x.id != b.dataset.rm); drawCart(); drawTabs(); } };
  ['#cn', '#cp', '#disc', '#mode'].forEach((sel) => { $(sel).oninput = () => { syncTabFields(); if (sel === '#disc') totals(); }; });

  $('#billForm').onsubmit = async (e) => {
    e.preventDefault();
    const a = amounts(); $('#err').textContent = '';
    const saveBtn = $('#save');
    saveBtn.disabled = true;
    saveBtn.innerHTML = `${spin()} Saving bill...`;
    try {
      if (!isValidPhone($('#cp').value)) { $('#err').textContent = 'Customer phone must be 10 digits'; saveBtn.textContent = 'Save and print bill'; saveBtn.disabled = false; return; }
      const b = await api('/bills', {
        method: 'POST', body: {
          items: a.rows.map((x) => ({ productId: x.id, qty: x.qty })), discount: Number($('#disc').value), paymentMode: $('#mode').value,
          customerName: $('#cn').value, customerPhone: $('#cp').value
        }
      });
      invoice(b, getAutoPrint());
      if (billTabs.length > 1) {
        billTabs = billTabs.filter((t) => t.id !== tab.id);
        activeBillId = billTabs[0].id;
      } else {
        tab.cart = []; tab.customerName = ''; tab.customerPhone = ''; tab.discount = '0'; tab.paymentMode = 'cash';
      }
      await billing(v);
    } catch (x) { $('#err').textContent = x.message; saveBtn.textContent = 'Save and print bill'; all = await api('/products'); saveBtn.disabled = false; }
  };
  loadTabFields();
  bgRefresh('/products', '#/billing', (fresh) => { all = fresh; if ($('#results')) drawResults(); });
}

/* ---------- invoice (print + WhatsApp) ---------- */
function sendWhatsApp(rawPhone, lines) {
  let digits = String(rawPhone || '').replace(/\D/g, '');
  if (digits.length < 10) {
    const entered = prompt('Enter 10-digit WhatsApp number:', rawPhone || '');
    if (!entered) return;
    digits = entered.replace(/\D/g, '');
  }
  if (digits.length === 11 && digits.startsWith('0')) digits = '91' + digits.slice(1);
  if (digits.length === 10) digits = '91' + digits;
  if (digits.length < 10) { alert('Enter a valid WhatsApp phone number'); return; }
  window.open(`https://wa.me/${digits}?text=${encodeURIComponent(lines.join('\n'))}`, '_blank', 'noopener');
}

function shopHeaderHtml() {
  const parts = [cfg.address ? esc(cfg.address) : '', cfg.phone ? `Ph: ${esc(cfg.phone)}` : ''].filter(Boolean);
  return `<h2>${esc(cfg.shop)}</h2><div>${parts.join(' · ')}</div>`;
}
function shopHeaderWa() {
  return [`*${cfg.shop}*`, [cfg.address, cfg.phone ? `Ph: ${cfg.phone}` : ''].filter(Boolean).join(' | ')].filter(Boolean);
}

function invoice(b, autoPrint = false) {
  const m = $('#modal');
  const paper = applyPaperSize(getPaperSize());
  m.innerHTML = `<div class="invoice paper-${paper}">
    <div class="print-bar no-print">
      <label class="chk-inline">Size:<select id="invPaper">${paperOptionsHtml(paper)}</select></label>
      <label class="chk-inline"><input type="checkbox" id="invAuto" ${getAutoPrint() ? 'checked' : ''}> Auto-print</label>
    </div>
    <div class="ctr">${shopHeaderHtml()}<div class="badge up" style="margin-top:4px">SELL BILL</div></div><hr>
    <div>Bill no: <b>${esc(b.billNo)}</b> (SELL)</div><div>Date: ${esc(b.date)}</div>
    ${b.customerName || b.customerPhone ? `<div>Customer: ${esc(b.customerName)} ${esc(b.customerPhone)}</div>` : ''}
    <table><thead><tr><th>Item</th><th class="r">Qty</th><th class="r">Rate</th><th class="r">Amount</th></tr></thead><tbody>
      ${b.items.map((i) => `<tr><td>${esc(i.name)}</td><td class="r">${i.qty}</td><td class="r">${i.price}</td><td class="r">${i.amount.toFixed(2)}</td></tr>`).join('')}</tbody></table><hr>
    <div class="line"><span>Subtotal</span><span>${money(b.subtotal)}</span></div><div class="line"><span>GST</span><span>${money(b.gst)}</span></div>
    ${b.discount > 0 ? `<div class="line"><span>Discount</span><span>- ${money(b.discount)}</span></div>` : ''}
    <div class="line total"><span>Total</span><span>${money(b.total)}</span></div><div>Paid by: ${esc(b.paymentMode.toUpperCase())}</div>
    <p class="ctr">Thank you. Visit again!</p>
    <div class="row no-print" style="justify-content:center;margin:10px 0 0"><button id="invWa" class="wa">Send on WhatsApp</button><button id="invPrint">Print bill</button><button id="invClose" class="ghost">Close</button></div></div>`;
  m.classList.remove('hidden');
  bindPrinterToolbar(m, { paperSel: '#invPaper', autoSel: '#invAuto' });
  $('#invWa').onclick = () => sendWhatsApp(b.customerPhone, [
    ...shopHeaderWa(),
    `*SELL BILL:* ${b.billNo}`,
    `Date: ${b.date}`,
    b.customerName ? `Customer: ${b.customerName}` : '',
    '------------------------',
    ...b.items.map((i) => `${i.name} (${i.qty} ${i.unit || ''} x ₹${i.price}) = ₹${i.amount.toFixed(2)}`),
    '------------------------',
    `Subtotal: ${money(b.subtotal)}`,
    b.gst > 0 ? `GST: ${money(b.gst)}` : '',
    b.discount > 0 ? `Discount: -${money(b.discount)}` : '',
    `*Total: ${money(b.total)}*`,
    `Paid by: ${b.paymentMode.toUpperCase()}`,
    'Thank you. Visit again!'
  ].filter(Boolean));
  $('#invPrint').onclick = () => { applyPaperSize(getPaperSize()); window.print(); };
  $('#invClose').onclick = () => m.classList.add('hidden');
  if (autoPrint) setTimeout(() => { applyPaperSize(getPaperSize()); window.print(); }, 140);
}

/* ---------- bills history & returns ---------- */
async function bills(v) {
  const isAdmin = user.role === 'admin';
  let list = [];
  v.innerHTML = `<div class="row"><h1>Bills</h1>${isAdmin ? '<button class="ghost" id="showRet">Returns log</button>' : ''}</div>
    <div id="retBox"></div>
    <div class="form-grid" style="margin-bottom:12px"><input id="s" placeholder="Search bill no, customer, or phone...">
    <div><label>From</label><input id="from" type="date"></div><div><label>To</label><input id="to" type="date"></div></div>
    <div class="card scroll"><table><thead><tr><th>Bill</th><th>Date</th><th>Customer</th><th>Paid by</th><th class="r">Total</th><th></th></tr></thead><tbody id="rows"></tbody></table></div><p id="sum"></p>`;
  const load = async () => {
    const qs = new URLSearchParams(Object.entries({ search: $('#s').value, from: $('#from').value, to: $('#to').value }).filter(([, x]) => x));
    await swrFetch('/bills?' + qs, '#/bills', (rows) => {
      list = rows;
      $('#rows').innerHTML = list.length ? list.map((b, i) => `<tr><td><span class="badge up">SELL</span> <b>${esc(b.billNo)}</b> ${b.returned ? '<span class="badge warn">Returned</span>' : ''}</td><td>${esc(b.date)}</td>
        <td>${esc(b.customerName) || '<span class="mute">Walk-in</span>'} <small class="mute">${esc(b.customerPhone)}</small></td><td><span class="badge">${esc(b.paymentMode.toUpperCase())}</span></td><td class="r">${money(b.total)}</td>
        <td class="r actions"><button class="ghost" data-i="${i}">View / print</button>${isAdmin && !b.returned ? `<button class="danger" data-ret="${i}">Return</button>` : ''}</td></tr>`).join('') : '<tr><td colspan="6" class="mute">No bills found.</td></tr>';
      $('#sum').innerHTML = `<b>${list.length}</b> bills, total <b>${money(list.reduce((s, b) => s + b.total, 0))}</b>`;
    });
  };
  if (isAdmin) {
    $('#showRet').onclick = safe(async () => {
      if ($('#retBox').innerHTML) { $('#retBox').innerHTML = ''; return; }
      const rets = await api('/returns');
      $('#retBox').innerHTML = `<div class="card scroll"><h3>Returned bills</h3>${rets.length ? `<table><thead><tr><th>Return no</th><th>Bill</th><th>Date</th><th>Customer</th><th>Reason</th><th class="r">Refund</th></tr></thead><tbody>
        ${rets.map((r) => `<tr><td><b>${esc(r.returnNo)}</b></td><td>${esc(r.billNo)}</td><td>${esc(r.date)}</td><td>${esc(r.customerName)}</td><td class="mute">${esc(r.reason)}</td><td class="r">${money(r.refundAmount)}</td></tr>`).join('')}</tbody></table>` : '<p class="mute">No returns yet.</p>'}</div>`;
    });
  }
  let t;['#s', '#from', '#to'].forEach((id) => ($(id).oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); }));
  $('#rows').onclick = safe(async (e) => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.i !== undefined) invoice(list[b.dataset.i]);
    if (b.dataset.ret !== undefined) {
      const bill = list[b.dataset.ret];
      const reason = (prompt(`Return reason for ${bill.billNo} (${money(bill.total)}):`) || '').trim();
      if (!reason) return;
      await api(`/bills/${bill.id}/return`, { method: 'POST', body: { reason } });
      await load();
    }
  });
  await load();
}

/* ---------- buying (stock purchase) ---------- */
async function buying(v) {
  if (user.role !== 'admin') { v.innerHTML = '<p class="err">Admin only</p>'; return; }
  let all = getCache.get('/products'), cart = [];
  if (!all) all = await api('/products');
  v.innerHTML = `<div class="row"><h1>Buy stock</h1>
      <div class="print-bar" style="margin:0">
        <label class="chk-inline">Printer:<select id="pPaper">${paperOptionsHtml()}</select></label>
        <label class="chk-inline"><input type="checkbox" id="pAuto" ${getAutoPrint() ? 'checked' : ''}> Auto-print</label>
        <a href="#/purchases" class="mute">View purchase bills</a>
      </div></div>
    <div class="billing">
      <section class="card">
        <div class="row" style="margin-bottom:8px"><input id="q" autofocus placeholder="Search product or scan barcode..."><button type="button" class="ghost" id="quickNew" style="white-space:nowrap">+ New item</button></div>
        <div id="quickForm"></div>
        <div id="results"><p class="mute">Search a product to add to this purchase bill.</p></div>
      </section>
      <form id="buyForm" class="card">
        <div class="scroll"><table><thead><tr><th>Item</th><th class="r">Qty *</th><th class="r">Buy rate (₹) *</th><th class="r">GST % *</th><th class="r">Amount</th><th></th></tr></thead><tbody id="cart"></tbody></table></div>
        <div class="form-grid" style="margin-top:12px">
          <div><label>Supplier name *</label><input id="sn" required></div>
          <div><label>Supplier phone *</label><input id="sp" type="tel" inputmode="numeric" maxlength="10" pattern="[0-9]{10}" required placeholder="10-digit mobile"></div>
          <div><label>Supplier bill no *</label><input id="sb" required></div>
          <div><label>Discount (₹) *</label><input id="disc" type="number" min="0" step="any" value="0" required></div>
          <div><label>Payment *</label><select id="mode" required><option value="cash">Cash</option><option value="upi">UPI</option><option value="card">Card</option><option value="credit">Credit (Due)</option></select></div>
        </div>
        <div class="line"><span>Subtotal</span><span id="st"></span></div><div class="line"><span>GST</span><span id="gt"></span></div>
        <div class="line"><span>Discount</span><span id="dt"></span></div><div class="line total"><span>Total</span><span id="tt"></span></div>
        <p id="err" class="err"></p><button id="save" type="submit" style="width:100%" disabled>Save and print purchase bill</button>
      </form>
    </div>`;

  const q = $('#q');
  const matches = () => { const n = q.value.trim().toLowerCase(); return n ? all.filter((p) => `${p.name} ${p.sku}`.toLowerCase().includes(n)).slice(0, 8) : []; };
  function drawResults() {
    const m = matches();
    $('#results').innerHTML = m.length ? m.map((p) => `<div class="pick" data-id="${p.id}"><span>${esc(p.name)}</span>
      <span class="mute">Cost: ${money(p.costPrice || p.price)} · Stock: ${p.stock} ${esc(p.unit)}</span></div>`).join('')
      : q.value.trim() ? `<p class="mute">No product found for "${esc(q.value)}". Click "+ New item" to create it.</p>` : '<p class="mute">Search a product to add to this purchase bill.</p>';
  }
  function add(p) {
    $('#err').textContent = '';
    const c = cart.find((x) => x.id === p.id);
    c ? (c.qty = Number(c.qty || 0) + 1) : cart.push({ ...p, qty: 1, buyCost: p.costPrice > 0 ? p.costPrice : p.price });
    q.value = ''; drawResults(); drawCart();
  }
  const amounts = () => {
    const rows = cart.filter((x) => x.qty > 0);
    const sub = rows.reduce((s, x) => s + Number(x.buyCost || 0) * x.qty, 0);
    const gst = rows.reduce((s, x) => s + Number(x.buyCost || 0) * x.qty * Number(x.gstPercent || 0) / 100, 0);
    const disc = Math.min(Math.max(Number($('#disc').value) || 0, 0), sub + gst);
    return { rows, sub, gst, disc, total: sub + gst - disc };
  };
  function totals() {
    const a = amounts();
    $('#st').textContent = money(a.sub); $('#gt').textContent = money(a.gst);
    $('#dt').textContent = a.disc ? '- ' + money(a.disc) : money(0);
    $('#tt').textContent = money(a.total); $('#save').disabled = !a.rows.length;
    cart.forEach((x) => { const c = $(`[data-amt="${x.id}"]`); if (c) c.textContent = money(Number(x.buyCost || 0) * Number(x.qty || 0)); });
  }
  function drawCart() {
    $('#cart').innerHTML = cart.length ? cart.map((x) => `<tr><td>${esc(x.name)}<div class="mute">Now: ${x.stock} ${esc(x.unit)}</div></td>
      <td class="r"><input class="qty" type="number" min="0.001" step="any" value="${x.qty}" data-f="qty" data-id="${x.id}" required></td>
      <td class="r"><input class="qty" type="number" min="0" step="any" value="${x.buyCost}" data-f="buyCost" data-id="${x.id}" required></td>
      <td class="r"><input class="qty" style="width:62px" type="number" min="0" max="100" step="any" value="${x.gstPercent}" data-f="gstPercent" data-id="${x.id}" required></td>
      <td class="r" data-amt="${x.id}"></td><td><button type="button" class="ghost" data-rm="${x.id}">✕</button></td></tr>`).join('')
      : '<tr><td colspan="6" class="mute">Purchase list is empty.</td></tr>';
    totals();
  }

  $('#quickNew').onclick = () => {
    if ($('#quickForm').innerHTML) { $('#quickForm').innerHTML = ''; return; }
    $('#quickForm').innerHTML = `<form class="card" id="qpf" style="margin-bottom:8px;background:#f8fafb">
      <div class="form-grid">
        <div><label>Name *</label><input name="name" required></div>
        <div><label>Barcode / SKU *</label><input name="sku" required></div>
        <div><label>Selling price (₹) *</label><input name="price" type="number" min="0" step="any" required></div>
        <div><label>Cost price (₹) *</label><input name="costPrice" type="number" min="0" step="any" value="0" required></div>
        <div><label>Unit *</label><input name="unit" value="pcs" required></div>
        <div><label>GST % *</label><input name="gstPercent" type="number" min="0" max="100" step="any" value="0" required></div>
        <input type="hidden" name="stock" value="0"><input type="hidden" name="lowStockLimit" value="5">
      </div>
      <div class="row" style="justify-content:flex-end;margin:10px 0 0"><button type="button" class="ghost" id="qCancel">Cancel</button><button>Create & add</button></div>
    </form>`;
    $('#qCancel').onclick = () => ($('#quickForm').innerHTML = '');
    $('#qpf').onsubmit = safe(async (e) => {
      e.preventDefault();
      const created = await api('/products', { method: 'POST', body: Object.fromEntries(new FormData(e.target)) });
      all.push(created); $('#quickForm').innerHTML = ''; add(created);
    });
  };

  bindPrinterToolbar(v);
  q.oninput = drawResults;
  attachPosKeyboard({
    q,
    resultsEl: $('#results'),
    formEl: $('#buyForm'),
    getMatches: matches,
    findExact: (n) => all.find((p) => p.sku && p.sku.toLowerCase() === n),
    onAdd: add,
    hasCart: () => cart.length > 0,
    defaultFocusEl: () => $('#sn'),
  });
  $('#results').onclick = (e) => { const r = e.target.closest('.pick'); if (r) add(all.find((p) => p.id == r.dataset.id)); };
  $('#cart').oninput = (e) => {
    const c = cart.find((x) => x.id == e.target.dataset.id); if (!c) return;
    const k = e.target.dataset.f;
    if (e.target.value === '') { c[k] = ''; totals(); return; }
    let val = Math.max(0, Number(e.target.value) || 0);
    if (k === 'gstPercent') val = Math.min(100, val);
    c[k] = val; totals();
  };
  $('#cart').onclick = (e) => { const b = e.target.closest('[data-rm]'); if (b) { cart = cart.filter((x) => x.id != b.dataset.rm); drawCart(); } };
  $('#disc').oninput = totals;

  $('#buyForm').onsubmit = async (e) => {
    e.preventDefault();
    const a = amounts(); $('#err').textContent = '';
    const saveBtn = $('#save');
    saveBtn.disabled = true;
    saveBtn.innerHTML = `${spin()} Saving purchase...`;
    try {
      if (!isValidPhone($('#sp').value)) { $('#err').textContent = 'Supplier phone must be 10 digits'; saveBtn.textContent = 'Save and print purchase bill'; saveBtn.disabled = false; return; }
      const p = await api('/purchases', {
        method: 'POST', body: {
          items: a.rows.map((x) => ({ productId: x.id, qty: x.qty, costPrice: x.buyCost, gstPercent: x.gstPercent })),
          discount: Number($('#disc').value), paymentMode: $('#mode').value,
          supplierName: $('#sn').value, supplierPhone: $('#sp').value, supplierBillNo: $('#sb').value
        }
      });
      purchaseInvoice(p, getAutoPrint()); await buying(v);
    } catch (x) { $('#err').textContent = x.message; saveBtn.textContent = 'Save purchase bill'; saveBtn.disabled = false; }
  };
  drawCart();
  bgRefresh('/products', '#/buying', (fresh) => { all = fresh; if ($('#results')) drawResults(); });
}

/* ---------- purchase bill (print) ---------- */
function purchaseInvoice(p, autoPrint = false) {
  const m = $('#modal');
  const paper = applyPaperSize(getPaperSize());
  m.innerHTML = `<div class="invoice paper-${paper}">
    <div class="print-bar no-print">
      <label class="chk-inline">Size:<select id="invPaper">${paperOptionsHtml(paper)}</select></label>
      <label class="chk-inline"><input type="checkbox" id="invAuto" ${getAutoPrint() ? 'checked' : ''}> Auto-print</label>
    </div>
    <div class="ctr">${shopHeaderHtml()}<div class="badge warn" style="margin-top:4px">BUY BILL (PURCHASE)</div></div><hr>
    <div>Purchase no: <b>${esc(p.purchaseNo)}</b> (BUY)</div><div>Date: ${esc(p.date)}</div>
    ${p.supplierName || p.supplierPhone ? `<div>Supplier: ${esc(p.supplierName)} ${esc(p.supplierPhone)}</div>` : ''}
    ${p.supplierBillNo ? `<div>Supplier bill: ${esc(p.supplierBillNo)}</div>` : ''}
    <table><thead><tr><th>Item</th><th class="r">Qty</th><th class="r">Rate</th><th class="r">Amount</th></tr></thead><tbody>
      ${p.items.map((i) => `<tr><td>${esc(i.name)}</td><td class="r">${i.qty} ${esc(i.unit)}</td><td class="r">${i.costPrice}</td><td class="r">${i.amount.toFixed(2)}</td></tr>`).join('')}</tbody></table><hr>
    <div class="line"><span>Subtotal</span><span>${money(p.subtotal)}</span></div><div class="line"><span>GST</span><span>${money(p.gst)}</span></div>
    ${p.discount > 0 ? `<div class="line"><span>Discount</span><span>- ${money(p.discount)}</span></div>` : ''}
    <div class="line total"><span>Total</span><span>${money(p.total)}</span></div><div>Paid by: ${esc(p.paymentMode.toUpperCase())} · Entered by: ${esc(p.buyer)}</div>
    <div class="row no-print" style="justify-content:center;margin:10px 0 0"><button id="invWa" class="wa">Send on WhatsApp</button><button id="invPrint">Print bill</button><button id="invClose" class="ghost">Close</button></div></div>`;
  m.classList.remove('hidden');
  bindPrinterToolbar(m, { paperSel: '#invPaper', autoSel: '#invAuto' });
  $('#invWa').onclick = () => sendWhatsApp(p.supplierPhone, [
    ...shopHeaderWa(),
    `*BUY BILL (PURCHASE):* ${p.purchaseNo}`,
    `Date: ${p.date}`,
    p.supplierName ? `Supplier: ${p.supplierName}` : '',
    p.supplierBillNo ? `Supplier bill: ${p.supplierBillNo}` : '',
    '------------------------',
    ...p.items.map((i) => `${i.name} (${i.qty} ${i.unit || ''} x ₹${i.costPrice}) = ₹${i.amount.toFixed(2)}`),
    '------------------------',
    `Subtotal: ${money(p.subtotal)}`,
    p.gst > 0 ? `GST: ${money(p.gst)}` : '',
    p.discount > 0 ? `Discount: -${money(p.discount)}` : '',
    `*Total: ${money(p.total)}*`,
    `Payment: ${p.paymentMode.toUpperCase()}`
  ].filter(Boolean));
  $('#invPrint').onclick = () => { applyPaperSize(getPaperSize()); window.print(); };
  $('#invClose').onclick = () => m.classList.add('hidden');
  if (autoPrint) setTimeout(() => { applyPaperSize(getPaperSize()); window.print(); }, 140);
}

/* ---------- purchase bills history ---------- */
async function purchases(v) {
  if (user.role !== 'admin') { v.innerHTML = '<p class="err">Admin only</p>'; return; }
  let list = [];
  v.innerHTML = `<div class="row"><h1>Purchase bills</h1><button id="newBuy">+ Buy stock</button></div>
    <div class="form-grid" style="margin-bottom:12px"><input id="s" placeholder="Search purchase no, supplier, or bill no...">
    <div><label>From</label><input id="from" type="date"></div><div><label>To</label><input id="to" type="date"></div></div>
    <div class="card scroll"><table><thead><tr><th>Purchase</th><th>Date</th><th>Supplier</th><th>Supplier bill</th><th>Paid by</th><th class="r">Total</th><th></th></tr></thead><tbody id="rows"></tbody></table></div><p id="sum"></p>`;
  $('#newBuy').onclick = () => (location.hash = '#/buying');
  const load = async () => {
    const qs = new URLSearchParams(Object.entries({ search: $('#s').value, from: $('#from').value, to: $('#to').value }).filter(([, x]) => x));
    await swrFetch('/purchases?' + qs, '#/purchases', (rows) => {
      list = rows;
      $('#rows').innerHTML = list.length ? list.map((p, i) => `<tr><td><span class="badge warn">BUY</span> <b>${esc(p.purchaseNo)}</b></td><td>${esc(p.date)}</td>
        <td>${esc(p.supplierName) || '<span class="mute">Walk-in supplier</span>'}</td><td class="mute">${esc(p.supplierBillNo)}</td>
        <td><span class="badge">${esc(p.paymentMode.toUpperCase())}</span></td><td class="r">${money(p.total)}</td>
        <td class="r"><button class="ghost" data-i="${i}">View / print</button></td></tr>`).join('') : '<tr><td colspan="7" class="mute">No purchase bills found.</td></tr>';
      $('#sum').innerHTML = `<b>${list.length}</b> purchase bills, total <b>${money(list.reduce((s, p) => s + p.total, 0))}</b>`;
    });
  };
  let t;['#s', '#from', '#to'].forEach((id) => ($(id).oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); }));
  $('#rows').onclick = (e) => { const b = e.target.closest('button'); if (b) purchaseInvoice(list[b.dataset.i]); };
  await load();
}

/* ---------- customers / udhaar ---------- */
async function customers(v) {
  let list = [];
  v.innerHTML = `<h1>Customers / Udhaar</h1>
    <form class="card" id="cf"><div class="form-grid">
      <div><label>Customer name *</label><input name="name" required></div>
      <div><label>Phone *</label><input name="phone" type="tel" inputmode="numeric" maxlength="10" pattern="[0-9]{10}" placeholder="10-digit mobile" required></div>
      <div><label>Opening Udhaar (₹) *</label><input name="creditBalance" type="number" min="0" step="any" value="0" required></div>
    </div><button style="margin-top:12px">Add customer</button></form>
    <div id="payPanel"></div>
    <input id="q" placeholder="Search customer name or phone..." style="margin-bottom:12px">
    <div class="card scroll"><table><thead><tr><th>Name</th><th>Phone</th><th class="r">Pending Udhaar</th><th></th></tr></thead><tbody id="rows"></tbody></table></div><p id="sum"></p>`;
  const load = async () => {
    await swrFetch('/customers?search=' + encodeURIComponent($('#q').value), '#/customers', (rows) => {
      list = rows;
      $('#rows').innerHTML = list.length ? list.map((c) => `<tr><td><b>${esc(c.name)}</b></td><td class="mute">${esc(c.phone)}</td>
        <td class="r ${c.creditBalance > 0 ? 'warn-text' : 'mute'}"><b>${money(c.creditBalance)}</b></td>
        <td class="r actions">${c.creditBalance > 0 ? `<button data-pay="${c.id}">Collect</button>` : ''}<button class="ghost" data-hist="${c.id}">History</button></td></tr>`).join('')
        : '<tr><td colspan="4" class="mute">No customers yet. Credit bills create customers automatically.</td></tr>';
      $('#sum').innerHTML = `Total pending Udhaar: <b>${money(list.reduce((s, c) => s + c.creditBalance, 0))}</b>`;
    });
  };
  $('#cf').onsubmit = safe(async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target));
    if (!isValidPhone(body.phone)) throw new Error('Customer phone must be 10 digits');
    await api('/customers', { method: 'POST', body });
    e.target.reset(); e.target.creditBalance.value = '0'; await load();
  });
  let t; $('#q').oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); };
  $('#rows').onclick = safe(async (e) => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.pay) {
      const c = list.find((x) => x.id == b.dataset.pay);
      $('#payPanel').innerHTML = `<form class="card" id="cpf"><h3>Collect Udhaar from ${esc(c.name)} (Due: ${money(c.creditBalance)})</h3>
        <div class="form-grid">
          <div><label>Amount (₹) *</label><input name="amount" type="number" min="0.01" max="${c.creditBalance}" step="any" value="${c.creditBalance}" required></div>
          <div><label>Mode *</label><select name="paymentMode" required><option value="cash">Cash</option><option value="upi">UPI</option><option value="card">Card</option></select></div>
          <div><label>Note *</label><input name="note" required></div>
        </div>
        <div class="row" style="justify-content:flex-end;margin:10px 0 0"><button type="button" class="ghost" id="pcCancel">Cancel</button><button>Save payment</button></div></form>`;
      $('#pcCancel').onclick = () => ($('#payPanel').innerHTML = '');
      $('#cpf').onsubmit = safe(async (ev) => {
        ev.preventDefault();
        await api(`/customers/${c.id}/pay`, { method: 'POST', body: Object.fromEntries(new FormData(ev.target)) });
        $('#payPanel').innerHTML = ''; await load();
      });
    }
    if (b.dataset.hist) {
      const c = list.find((x) => x.id == b.dataset.hist);
      const hist = await api(`/customers/${c.id}/payments`);
      $('#payPanel').innerHTML = `<div class="card"><div class="card-head"><h3>Payment history — ${esc(c.name)}</h3><button class="ghost" id="phClose">Close</button></div>
        ${hist.length ? `<table><thead><tr><th>Date</th><th>Mode</th><th>Note</th><th>By</th><th class="r">Amount</th></tr></thead><tbody>
          ${hist.map((h) => `<tr><td>${esc(h.date)}</td><td>${esc(h.paymentMode.toUpperCase())}</td><td>${esc(h.note)}</td><td class="mute">${esc(h.receivedBy)}</td><td class="r">${money(h.amount)}</td></tr>`).join('')}</tbody></table>` : '<p class="mute">No payments recorded yet.</p>'}</div>`;
      $('#phClose').onclick = () => ($('#payPanel').innerHTML = '');
    }
  });
  await load();
}

/* ---------- suppliers (due ledger) ---------- */
async function suppliers(v) {
  if (user.role !== 'admin') { v.innerHTML = '<p class="err">Admin only</p>'; return; }
  let list = [];
  v.innerHTML = `<h1>Suppliers</h1>
    <form class="card" id="suf"><div class="form-grid">
      <div><label>Supplier name *</label><input name="name" required></div>
      <div><label>Phone *</label><input name="phone" type="tel" inputmode="numeric" maxlength="10" pattern="[0-9]{10}" placeholder="10-digit mobile" required></div>
      <div><label>Opening due (₹) *</label><input name="dueBalance" type="number" min="0" step="any" value="0" required></div>
    </div><button style="margin-top:12px">Add supplier</button></form>
    <div id="payPanel"></div>
    <input id="q" placeholder="Search supplier name or phone..." style="margin-bottom:12px">
    <div class="card scroll"><table><thead><tr><th>Supplier</th><th>Phone</th><th class="r">Pending Due</th><th></th></tr></thead><tbody id="rows"></tbody></table></div><p id="sum"></p>`;
  const load = async () => {
    await swrFetch('/suppliers?search=' + encodeURIComponent($('#q').value), '#/suppliers', (rows) => {
      list = rows;
      $('#rows').innerHTML = list.length ? list.map((s) => `<tr><td><b>${esc(s.name)}</b></td><td class="mute">${esc(s.phone)}</td>
        <td class="r ${s.dueBalance > 0 ? 'warn-text' : 'mute'}"><b>${money(s.dueBalance)}</b></td>
        <td class="r actions">${s.dueBalance > 0 ? `<button data-pay="${s.id}">Pay due</button>` : ''}<button class="ghost" data-hist="${s.id}">History</button></td></tr>`).join('')
        : '<tr><td colspan="4" class="mute">No suppliers yet. Credit purchases create suppliers automatically.</td></tr>';
      $('#sum').innerHTML = `Total supplier due: <b>${money(list.reduce((s, x) => s + x.dueBalance, 0))}</b>`;
    });
  };
  $('#suf').onsubmit = safe(async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target));
    if (!isValidPhone(body.phone)) throw new Error('Supplier phone must be 10 digits');
    await api('/suppliers', { method: 'POST', body });
    e.target.reset(); e.target.dueBalance.value = '0'; await load();
  });
  let t; $('#q').oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); };
  $('#rows').onclick = safe(async (e) => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.pay) {
      const s = list.find((x) => x.id == b.dataset.pay);
      $('#payPanel').innerHTML = `<form class="card" id="spf"><h3>Pay ${esc(s.name)} (Due: ${money(s.dueBalance)})</h3>
        <div class="form-grid">
          <div><label>Amount (₹) *</label><input name="amount" type="number" min="0.01" max="${s.dueBalance}" step="any" value="${s.dueBalance}" required></div>
          <div><label>Mode *</label><select name="paymentMode" required><option value="cash">Cash</option><option value="upi">UPI</option><option value="card">Card</option></select></div>
          <div><label>Note *</label><input name="note" required></div>
        </div>
        <div class="row" style="justify-content:flex-end;margin:10px 0 0"><button type="button" class="ghost" id="psCancel">Cancel</button><button>Record payment</button></div></form>`;
      $('#psCancel').onclick = () => ($('#payPanel').innerHTML = '');
      $('#spf').onsubmit = safe(async (ev) => {
        ev.preventDefault();
        await api(`/suppliers/${s.id}/pay`, { method: 'POST', body: Object.fromEntries(new FormData(ev.target)) });
        $('#payPanel').innerHTML = ''; await load();
      });
    }
    if (b.dataset.hist) {
      const s = list.find((x) => x.id == b.dataset.hist);
      const hist = await api(`/suppliers/${s.id}/payments`);
      $('#payPanel').innerHTML = `<div class="card"><div class="card-head"><h3>Payment history — ${esc(s.name)}</h3><button class="ghost" id="shClose">Close</button></div>
        ${hist.length ? `<table><thead><tr><th>Date</th><th>Mode</th><th>Note</th><th>By</th><th class="r">Amount</th></tr></thead><tbody>
          ${hist.map((h) => `<tr><td>${esc(h.date)}</td><td>${esc(h.paymentMode.toUpperCase())}</td><td>${esc(h.note)}</td><td class="mute">${esc(h.paidBy)}</td><td class="r">${money(h.amount)}</td></tr>`).join('')}</tbody></table>` : '<p class="mute">No payments recorded yet.</p>'}</div>`;
      $('#shClose').onclick = () => ($('#payPanel').innerHTML = '');
    }
  });
  await load();
}

/* ---------- expenses ---------- */
async function expenses(v) {
  if (user.role !== 'admin') { v.innerHTML = '<p class="err">Admin only</p>'; return; }
  let list = [];
  v.innerHTML = `<h1>Expenses</h1>
    <form class="card" id="ef"><div class="form-grid">
      <div><label>Title *</label><input name="title" required></div>
      <div><label>Category *</label><select name="category" required><option value="rent">Rent</option><option value="electricity">Electricity / EB</option><option value="salary">Salary</option><option value="transport">Transport</option><option value="maintenance">Maintenance</option><option value="general">General</option></select></div>
      <div><label>Amount (₹) *</label><input name="amount" type="number" min="0.01" step="any" required></div>
      <div><label>Mode *</label><select name="paymentMode" required><option value="cash">Cash</option><option value="upi">UPI</option><option value="card">Card</option></select></div>
      <div><label>Notes *</label><input name="notes" required></div>
    </div><button style="margin-top:12px">Add expense</button></form>
    <div class="form-grid" style="margin-bottom:12px"><input id="s" placeholder="Search expenses by title, category, or notes...">
      <div><label>From</label><input id="from" type="date"></div><div><label>To</label><input id="to" type="date"></div></div>
    <div class="card scroll"><table><thead><tr><th>Date</th><th>Title</th><th>Category</th><th>Mode</th><th>Notes</th><th class="r">Amount</th><th></th></tr></thead><tbody id="rows"></tbody></table></div><p id="sum"></p>`;
  const load = async () => {
    const qs = new URLSearchParams(Object.entries({ search: $('#s').value, from: $('#from').value, to: $('#to').value }).filter(([, x]) => x));
    await swrFetch('/expenses?' + qs, '#/expenses', (rows) => {
      list = rows;
      $('#rows').innerHTML = list.length ? list.map((x) => `<tr><td>${esc(x.date)}</td><td><b>${esc(x.title)}</b></td><td><span class="badge">${esc(x.category)}</span></td>
        <td>${esc(x.paymentMode.toUpperCase())}</td><td class="mute">${esc(x.notes)}</td><td class="r"><b>${money(x.amount)}</b></td>
        <td class="r"><button class="danger" data-del="${x.id}">Delete</button></td></tr>`).join('') : '<tr><td colspan="7" class="mute">No expenses found.</td></tr>';
      $('#sum').innerHTML = `<b>${list.length}</b> expenses, total <b>${money(list.reduce((s, x) => s + x.amount, 0))}</b>`;
    });
  };
  $('#ef').onsubmit = safe(async (e) => {
    e.preventDefault();
    await api('/expenses', { method: 'POST', body: Object.fromEntries(new FormData(e.target)) });
    e.target.reset(); await load();
  });
  let t;['#s', '#from', '#to'].forEach((id) => ($(id).oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); }));
  $('#rows').onclick = safe(async (e) => {
    const b = e.target.closest('[data-del]'); if (!b) return;
    if (confirm('Delete this expense?')) { await api(`/expenses/${b.dataset.del}`, { method: 'DELETE' }); await load(); }
  });
  await load();
}

/* ---------- stock log ---------- */
async function stockLog(v) {
  if (user.role !== 'admin') { v.innerHTML = '<p class="err">Admin only</p>'; return; }
  v.innerHTML = `<h1>Stock log</h1><input id="q" placeholder="Search product, ref no, or reason..." style="margin-bottom:12px">
    <div class="card scroll"><table><thead><tr><th>Date</th><th>Product</th><th>Reason</th><th>Ref no</th><th class="r">Qty change</th><th>By</th></tr></thead><tbody id="rows"></tbody></table></div>`;
  const load = async () => {
    await swrFetch('/stock-logs?search=' + encodeURIComponent($('#q').value), '#/stock-log', (list) => {
      $('#rows').innerHTML = list.length ? list.map((l) => `<tr><td>${esc(l.date)}</td><td><b>${esc(l.productName)}</b></td>
        <td><span class="badge">${esc(l.reason)}</span></td><td class="mute">${esc(l.refNo)}</td>
        <td class="r ${l.changeQty >= 0 ? 'up-text' : 'err'}"><b>${l.changeQty > 0 ? '+' : ''}${l.changeQty}</b></td><td class="mute">${esc(l.userName)}</td></tr>`).join('')
        : '<tr><td colspan="6" class="mute">No stock movements logged yet.</td></tr>';
    });
  };
  let t; $('#q').oninput = () => { clearTimeout(t); t = setTimeout(safe(load), 250); };
  await load();
}

async function downloadExport(table = 'all') {
  await withLoader('Preparing CSV export...', async () => {
    const r = await fetch('/api/export/csv?table=' + encodeURIComponent(table));
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(d.message || `Export failed (HTTP ${r.status})`);
    }
    const cd = r.headers.get('Content-Disposition') || '';
    const m = /filename="([^"]+)"/.exec(cd);
    const fname = m ? m[1] : `shop-data.${table === 'zip' ? 'zip' : 'csv'}`;
    const blob = await r.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = fname;
    a.click();
    URL.revokeObjectURL(a.href);
  });
}

/* ---------- staff & shop settings ---------- */
async function staff(v) {
  if (user.role !== 'admin') { v.innerHTML = '<p class="err">Admin only</p>'; return; }
  v.innerHTML = `<h1>Staff &amp; Shop</h1>
    <form class="card" id="shopf"><h3>Shop details</h3><div class="form-grid">
      <div><label>Shop name *</label><input name="shopName" value="${esc(cfg.shop)}" required></div>
      <div><label>Shop address *</label><input name="shopAddress" value="${esc(cfg.address)}" required></div>
      <div><label>Shop phone *</label><input name="shopPhone" type="tel" inputmode="numeric" maxlength="10" pattern="[0-9]{10}" value="${esc(cfg.phone || '')}" required></div></div>
      <button style="margin-top:12px">Update shop details</button></form>
    <div class="card"><h3>Export Shop Details &amp; All Data (Admin only)</h3>
      <p class="mute" style="margin:-4px 0 12px">Download complete shop info, staff, products, sell &amp; buy bills, Udhaar, suppliers, expenses, returns, and stock logs.</p>
      <div class="row" style="justify-content:flex-start">
        <button type="button" id="expAll">Download Full Shop CSV</button>
        <button type="button" class="ghost" id="expZip">Download All CSVs (ZIP)</button>
        <select id="expTbl" style="width:auto">
          <option value="shop">Shop Details</option>
          <option value="products">Products</option>
          <option value="bills">Sell Bills</option>
          <option value="bill_items">Sell Bill Items</option>
          <option value="purchases">Purchase (Buy) Bills</option>
          <option value="purchase_items">Purchase Items</option>
          <option value="customers">Customers / Udhaar</option>
          <option value="customer_payments">Customer Payments</option>
          <option value="suppliers">Suppliers / Dues</option>
          <option value="supplier_payments">Supplier Payments</option>
          <option value="expenses">Expenses</option>
          <option value="returns">Bill Returns</option>
          <option value="stock_logs">Stock Logs</option>
          <option value="users">Staff &amp; Admins</option>
        </select>
        <button type="button" class="ghost" id="expOne">Download Table CSV</button>
      </div>
    </div>
    <form class="card" id="sf" autocomplete="off"><h3>Add staff</h3><div class="form-grid">
    <div><label>Name *</label><input name="name" autocomplete="off" required></div><div><label>Email *</label><input name="email" type="email" placeholder="staff@gmail.com" autocomplete="off" required></div>
    <div><label>Password *</label><div class="pw-wrap"><input id="staffPw" name="password" type="password" minlength="8" placeholder="Min 8 chars (e.g. Staff@123)" autocomplete="new-password" required><button type="button" id="toggleStaffPw" class="pw-toggle" aria-label="Show password">Show</button></div><small id="staffPwHint" class="pw-hint">Min 8 chars with a letter, a number &amp; a special char (e.g. Staff@123)</small></div>
    <div><label>Role *</label><select name="role" required><option value="staff">Staff (billing)</option><option value="admin">Admin</option></select></div></div>
    <button style="margin-top:12px">Add staff</button></form>
    <div class="card scroll"><table><thead><tr><th>Name</th><th>Email</th><th>Role</th><th></th></tr></thead><tbody id="rows"></tbody></table></div>`;
  $('#shopf').onsubmit = safe(async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target));
    if (!isValidPhone(body.shopPhone)) throw new Error('Shop phone must be 10 digits');
    const res = await api('/shop', { method: 'PUT', body });
    cfg.shop = res.shop; cfg.address = res.address; cfg.phone = res.phone;
    $('#shopName').textContent = cfg.shop; document.title = cfg.shop;
    alert('Shop details updated');
  });
  $('#expAll').onclick = safe(() => downloadExport('all'));
  $('#expZip').onclick = safe(() => downloadExport('zip'));
  $('#expOne').onclick = safe(() => downloadExport($('#expTbl').value));
  let list = [];
  const load = async () => {
    await swrFetch('/users', '#/staff', (rows) => {
      list = rows;
      $('#rows').innerHTML = list.map((u) => `<tr><td>${esc(u.name)}</td><td>${esc(u.email)}</td><td><span class="role-badge ${u.role === 'admin' ? 'admin' : 'staff'}">${esc(u.role.toUpperCase())}</span></td>
        <td class="r"><button class="danger" data-id="${u.id}">Remove</button></td></tr>`).join('');
    });
  };
  $('#toggleStaffPw').onclick = () => {
    const pw = $('#staffPw');
    const showPw = pw.type === 'password';
    pw.type = showPw ? 'text' : 'password';
    $('#toggleStaffPw').textContent = showPw ? 'Hide' : 'Show';
  };
  $('#staffPw').oninput = () => updatePwHint($('#staffPw'), $('#staffPwHint'), 'Staff@123');
  $('#sf').onsubmit = safe(async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target));
    if (!isValidEmail(body.email)) throw new Error('Enter a valid email address');
    const pwMsg = passwordError(body.password);
    if (pwMsg) throw new Error(pwMsg);
    await api('/users', { method: 'POST', body });
    e.target.reset();
    $('#staffPw').type = 'password';
    $('#toggleStaffPw').textContent = 'Show';
    updatePwHint($('#staffPw'), $('#staffPwHint'), 'Staff@123');
    await load();
  });
  $('#rows').onclick = safe(async (e) => {
    const b = e.target.closest('button'); if (!b) return;
    const u = list.find((x) => x.id == b.dataset.id);
    if (confirm(`Remove ${u.name}?`)) { await api(`/users/${u.id}`, { method: 'DELETE' }); await load(); }
  });
  await load();
}

/* ---------- support (all pages & standalone tab) ---------- */
function buildSupportFormHtml(showClose = false) {
  const name = user ? user.name : '';
  const email = user ? user.email : '';
  const phone = user ? (cfg.phone || '') : '';
  return `<form class="sup-form" style="display:grid;gap:10px">
    <div class="form-grid">
      <div><label>Your name *</label><input name="name" value="${esc(name)}" required></div>
      <div><label>Your email *</label><input name="email" type="email" value="${esc(email)}" placeholder="you@gmail.com" required></div>
      <div><label>Phone (optional)</label><input name="phone" type="tel" inputmode="numeric" maxlength="10" pattern="[0-9]{10}" value="${esc(phone)}" placeholder="10-digit mobile"></div>
      <div><label>Issue category *</label>
        <select name="category" required>
          <option value="Bug / Error">Bug / Error</option>
          <option value="Login / OTP Issue">Login / OTP Issue</option>
          <option value="Billing / GST Issue">Billing / GST Issue</option>
          <option value="Shop / Staff Account">Shop / Staff Account</option>
          <option value="Feature Request">Feature Request</option>
          <option value="Other">Other</option>
        </select>
      </div>
    </div>
    <div><label>Subject *</label><input name="subject" maxlength="150" required></div>
    <div><label>Issue details *</label><textarea name="message" rows="4" minlength="5" placeholder="Briefly describe what happened or any error message..." required style="width:100%;padding:9px 11px;border:1px solid var(--line);border-radius:10px;font:inherit;resize:vertical"></textarea></div>
    <div>
      <label>Attach photo / screenshot (optional, PNG/JPG/WebP)</label>
      <input type="file" class="sup-photo" accept="image/png,image/jpeg,image/webp,image/gif">
      <div class="sup-preview hidden"></div>
    </div>
    <p class="login-err sup-err"></p>
    <div class="ok-box sup-ok"></div>
    <div class="row" style="margin:2px 0 0">
      <button type="submit" class="sup-btn">Send Report</button>
      ${showClose ? '<button type="button" class="ghost sup-close">Close</button>' : ''}
    </div>
  </form>`;
}

function readSupportPhoto(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('Could not read the selected photo.'));
    reader.onload = () => {
      const dataUrl = String(reader.result || '');
      if (file.size <= 900 * 1024 || file.type === 'image/gif') {
        resolve({ name: file.name || 'screenshot.png', data: dataUrl });
        return;
      }
      const img = new Image();
      img.onerror = () => resolve({ name: file.name || 'screenshot.jpg', data: dataUrl });
      img.onload = () => {
        const maxSide = 1400;
        const scale = Math.min(1, maxSide / Math.max(img.width || 1, img.height || 1));
        const w = Math.max(1, Math.round((img.width || 1) * scale));
        const h = Math.max(1, Math.round((img.height || 1) * scale));
        const canvas = document.createElement('canvas');
        canvas.width = w; canvas.height = h;
        canvas.getContext('2d').drawImage(img, 0, 0, w, h);
        const out = canvas.toDataURL('image/jpeg', 0.82);
        const outName = (file.name || 'screenshot').replace(/\.[^.]+$/, '') + '.jpg';
        resolve({ name: outName, data: out });
      };
      img.src = dataUrl;
    };
    reader.readAsDataURL(file);
  });
}

function wireSupportForm(root, { pageLabel, onSubmitted } = {}) {
  const form = $('.sup-form', root);
  const errEl = $('.sup-err', root);
  const okEl = $('.sup-ok', root);
  const btn = $('.sup-btn', root);
  const fileInp = $('.sup-photo', root);
  const previewEl = $('.sup-preview', root);
  let attachedPhoto = null;

  const clearPhoto = () => {
    attachedPhoto = null;
    if (fileInp) fileInp.value = '';
    if (previewEl) { previewEl.innerHTML = ''; previewEl.classList.add('hidden'); }
  };

  if (fileInp) {
    fileInp.onchange = async () => {
      errEl.textContent = '';
      const f = fileInp.files?.[0];
      if (!f) { clearPhoto(); return; }
      if (!f.type.startsWith('image/')) {
        clearPhoto();
        errEl.textContent = 'Please select an image file (PNG, JPG, WebP, or GIF).';
        return;
      }
      if (f.size > 10 * 1024 * 1024) {
        clearPhoto();
        errEl.textContent = 'Photo is too large (max 10 MB before compression).';
        return;
      }
      try {
        attachedPhoto = await readSupportPhoto(f);
        previewEl.innerHTML = `<img src="${attachedPhoto.data}" alt="Preview">
          <div style="flex:1;min-width:0"><div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(attachedPhoto.name)}</div>
          <small class="mute">Ready to attach with your report</small></div>
          <button type="button" class="ghost sup-rm-photo">Remove</button>`;
        previewEl.classList.remove('hidden');
        $('.sup-rm-photo', previewEl).onclick = clearPhoto;
      } catch (err) {
        clearPhoto();
        errEl.textContent = err.message;
      }
    };
  }

  form.onsubmit = async (e) => {
    e.preventDefault();
    errEl.textContent = '';
    okEl.innerHTML = '';
    btn.disabled = true;
    btn.textContent = 'Sending...';
    const reporterEmail = form.email.value.trim();
    try {
      const body = Object.fromEntries(new FormData(form));
      if (!isValidEmail(body.email)) throw new Error('Enter a valid email address');
      if (body.phone && !isValidPhone(body.phone)) throw new Error('Phone number must be 10 digits');
      body.page = pageLabel || (user ? (location.hash.slice(1) || '/') : 'Login / Register');
      if (attachedPhoto) {
        body.photoName = attachedPhoto.name;
        body.photoData = attachedPhoto.data;
      }
      const res = await api('/support', { method: 'POST', body });
      const tNo = esc(res.ticket?.ticketNo || '');
      const pId = esc(res.ticket?.photoId || '');
      const photoNote = pId ? ` (Photo ID: <b>${pId}</b>)` : '';
      if (res.ackDelivered) {
        okEl.innerHTML = `Report submitted! Ticket <b>${tNo}</b>${photoNote} has been sent to <b>${esc(reporterEmail)}</b>.`;
      } else {
        okEl.innerHTML = `Report submitted! Your ticket number is <b>${tNo}</b>${photoNote}.`;
      }
      form.subject.value = '';
      form.message.value = '';
      clearPhoto();
      if (onSubmitted) await onSubmitted(res);
    } catch (x) {
      errEl.textContent = x.message;
    } finally {
      btn.disabled = false;
      btn.textContent = 'Send Report';
    }
  };
}

function openSupportPhotoModal(url, name) {
  const m = $('#modal');
  m.innerHTML = `<div class="sup-photo-modal">
    <div class="row" style="margin-bottom:10px">
      <h3 style="margin:0">${esc(name || 'Uploaded Screenshot')}</h3>
      <button type="button" class="ghost sup-px">Close</button>
    </div>
    <img src="${esc(url)}" alt="${esc(name || 'Support photo')}">
  </div>`;
  m.classList.remove('hidden');
  $('.sup-px', m).onclick = () => m.classList.add('hidden');
}

function openSupportModal(pageLabel) {
  const m = $('#modal');
  m.innerHTML = `<div class="support-modal">
    <div class="row" style="margin-bottom:8px">
      <div><h3 style="margin:0">${esc(cfg.appName || 'NexaBill')} Support</h3>
      <span class="mute" style="font-size:12.5px">Submit an issue and receive your ticket number by email.</span></div>
      <button type="button" class="ghost sup-x">✕</button>
    </div>
    ${buildSupportFormHtml(true)}
  </div>`;
  m.classList.remove('hidden');
  const close = () => m.classList.add('hidden');
  $('.sup-x', m).onclick = close;
  $('.sup-close', m).onclick = close;
  wireSupportForm(m, { pageLabel });
}

async function support(v) {
  v.innerHTML = `<div class="row"><h1>Support &amp; Issue Report</h1>
      <span class="badge up">Ticket Support</span></div>
    <div class="support-grid">
      <div class="card"><h3>Report an issue</h3>
        <p class="mute" style="margin:-4px 0 12px">Send bugs, login/OTP problems, billing queries, or attach a screenshot. A ticket number will be sent to your email.</p>
        <div id="supPageForm">${buildSupportFormHtml(false)}</div>
      </div>
      <div class="card"><h3>How support works</h3>
        <ul class="mute" style="margin:0;padding-left:18px;display:grid;gap:8px;font-size:13px">
          <li>Fill in the issue details, attach an optional screenshot, and click <b>Send Report</b>.</li>
          <li>A unique ticket number (e.g. <b>SUP-0001</b>) is generated and sent to your email.</li>
          <li>Our support team receives your report (with your photo) and replies to your email.</li>
          <li>You can also open <b>Support</b> anytime from the top bar on any page.</li>
        </ul>
      </div>
    </div>
    <div class="card scroll" style="margin-top:16px"><h3>Recent reports from this shop</h3>
      <table><thead><tr><th>Ticket</th><th>Date</th><th>Category</th><th>Subject</th><th>Photo</th><th>Status</th></tr></thead>
      <tbody id="supRows"></tbody></table>
    </div>`;

  const loadTickets = async () => {
    await swrFetch('/support', '#/support', (list) => {
      $('#supRows').innerHTML = list.length ? list.map((t) => `<tr>
        <td><b>${esc(t.ticketNo)}</b></td>
        <td class="mute">${esc(t.date)}</td>
        <td><span class="badge">${esc(t.category)}</span></td>
        <td><b>${esc(t.subject)}</b><div class="mute" style="font-size:12px">${esc(t.message)}</div></td>
        <td>${t.hasPhoto ? `<button type="button" class="ghost" data-photo="${esc(t.photoUrl)}" data-pname="${esc((t.photoId ? t.photoId + ' · ' : '') + (t.photoName || 'Photo'))}">${esc(t.photoId || 'View photo')}</button>` : '<span class="mute">—</span>'}</td>
        <td>${t.delivered ? '<span class="badge up">Submitted</span>' : '<span class="badge warn">Saved</span>'}</td>
      </tr>`).join('') : '<tr><td colspan="6" class="mute">No support reports submitted yet.</td></tr>';
    });
  };
  $('#supRows').onclick = (e) => {
    const b = e.target.closest('[data-photo]');
    if (b) openSupportPhotoModal(b.dataset.photo, b.dataset.pname);
  };
  wireSupportForm($('#supPageForm'), { pageLabel: '/support', onSubmitted: loadTickets });
  await loadTickets();
}

const loginSupBtn = $('#loginSupportBtn');
if (loginSupBtn) loginSupBtn.onclick = () => openSupportModal('Login / Register');
const topSupBtn = $('#topSupportBtn');
if (topSupBtn) topSupBtn.onclick = () => openSupportModal();

/* ---------- NexaAI Agentic Copilot ---------- */
function formatAiText(raw) {
  const lines = String(raw || '').split('\n');
  let html = '';
  let inList = false;
  const inline = (s) => esc(s)
    .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
  for (const line of lines) {
    const t = line.trim();
    if (t.startsWith('- ')) {
      if (!inList) { html += '<ul>'; inList = true; }
      html += `<li>${inline(t.slice(2))}</li>`;
    } else {
      if (inList) { html += '</ul>'; inList = false; }
      if (t) html += `<div style="margin-bottom:4px">${inline(t)}</div>`;
    }
  }
  if (inList) html += '</ul>';
  return html || '<div></div>';
}

async function aiCopilot(v) {
  const isAdmin = user.role === 'admin';
  if (!aiStatusInfo) aiStatusInfo = await api('/ai/status', { loader: false }).catch(() => ({ label: 'Smart Local Engine (Free)', cloudConfigured: false }));
  if (!aiMessages.length) {
    aiMessages.push({
      role: 'assistant',
      text: `Vanakkam **${user.name}**! I am **NexaAI**, your Agentic Shop Copilot for **${cfg.shop}**.\n- Ask live business insights (sales, profit, top sellers, low stock, pending Udhaar).\n- Or tell me an action like \`bill Ravi 9876543210 2 Sugar 1kg upi\`${isAdmin ? ', `add expense EB bill 1200 upi`, or `restock Sugar 1kg 20`' : ''}. I will always ask your confirmation before saving.`,
      tools: [],
    });
  }

  const prompts = [
    { label: "Today's sales", q: "Today's sales summary" },
    { label: 'Low stock & reorder', q: 'Low stock and reorder suggestions' },
    { label: 'Top & slow sellers', q: 'Top and low selling products this month' },
    { label: 'Pending Udhaar', q: 'Pending Udhaar customers' },
    { label: 'Recent bills', q: 'Show recent bills' },
  ];
  if (isAdmin) {
    prompts.push({ label: 'Monthly profit & expenses', q: 'Monthly profit and expenses' });
    prompts.push({ label: 'Supplier dues', q: 'Supplier dues' });
  }

  v.innerHTML = `<div class="row">
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <h1 style="margin:0">NexaAI Copilot</h1>
        <span class="badge up" id="aiEngineBadge">${esc(aiStatusInfo.label || 'Smart Local Engine (Free)')}</span>
      </div>
      <button type="button" class="ghost" id="aiClear">Clear chat</button>
    </div>
    <div class="ai-shell">
      <div class="card" style="padding:12px 14px">
        <div class="ai-chips" id="aiChips">${prompts.map((p) => `<button type="button" class="ai-chip" data-q="${esc(p.q)}">${esc(p.label)}</button>`).join('')}</div>
      </div>
      <div class="card">
        <div class="ai-feed" id="aiFeed"></div>
        <form class="ai-compose" id="aiForm" style="margin-top:10px">
          <input id="aiInput" placeholder='Ask about sales, low stock, Udhaar, or type "bill Ravi 9876543210 2 ..."'>
          <button type="submit" id="aiSendBtn">Ask AI</button>
        </form>
        ${aiStatusInfo.cloudConfigured ? '' : '<small class="mute" style="display:block;margin-top:7px">Running on built-in Free Local Tool Agent (unlimited forever). Optional: add a free <code>GEMINI_API_KEY</code> or <code>GROQ_API_KEY</code> env var for conversational Tanglish/Tamil AI.</small>'}
      </div>
    </div>`;

  const feed = $('#aiFeed');
  const drawFeed = () => {
    feed.innerHTML = aiMessages.map((m, idx) => {
      if (m.role === 'user') return `<div class="ai-msg user">${esc(m.text)}</div>`;
      const toolsHtml = m.tools && m.tools.length
        ? `<div class="ai-tools">${m.tools.map((t) => `<span class="ai-tool-pill">${esc(t)}</span>`).join('')}</div>`
        : '';
      let actHtml = '';
      const act = m.pendingAction;
      if (act && !act.done && !act.cancelled) {
        actHtml = `<div class="ai-act-card">
          <div class="ai-act-head">${esc(act.title)}</div>
          <div class="ai-act-grid">${(act.fields || []).map((f) => `<div class="ai-act-row"><span>${esc(f.label)}</span><span>${esc(f.value)}</span></div>`).join('')}</div>
          <div class="row" style="margin:0;justify-content:flex-end;gap:8px">
            <button type="button" class="ghost" data-ai-cancel="${idx}">Cancel</button>
            <button type="button" data-ai-confirm="${idx}">Confirm &amp; Execute</button>
          </div>
        </div>`;
      } else if (act && act.done) {
        actHtml = `<div class="ok-box" style="margin-top:8px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <span>${esc(act.doneMessage || 'Done!')}</span>
          ${act.billResult ? `<button type="button" class="ghost" data-ai-print="${idx}">View / Print Bill</button>` : ''}
        </div>`;
      } else if (act && act.cancelled) {
        actHtml = `<div class="mute" style="margin-top:6px;font-size:12px">Cancelled.</div>`;
      }
      return `<div class="ai-msg bot">${toolsHtml}${formatAiText(m.text)}${actHtml}</div>`;
    }).join('');
    feed.scrollTop = feed.scrollHeight;
  };
  drawFeed();

  let busy = false;
  const sendQuestion = async (qText) => {
    const msg = String(qText || '').trim();
    if (!msg || busy) return;
    busy = true;
    $('#aiInput').value = '';
    $('#aiSendBtn').disabled = true;
    const history = aiMessages.slice(-6).map((m) => ({ role: m.role, text: m.text }));
    aiMessages.push({ role: 'user', text: msg });
    aiMessages.push({ role: 'assistant', text: 'Checking live shop data...', tools: [] });
    drawFeed();
    try {
      const res = await api('/ai/chat', { method: 'POST', body: { message: msg, history }, loader: false });
      aiMessages[aiMessages.length - 1] = {
        role: 'assistant',
        text: res.reply,
        tools: res.toolCalls || [],
        pendingAction: res.pendingAction || null,
      };
      if (res.engineLabel) {
        aiStatusInfo.label = res.engineLabel;
        const badge = $('#aiEngineBadge');
        if (badge) badge.textContent = res.engineLabel;
      }
    } catch (e) {
      aiMessages[aiMessages.length - 1] = { role: 'assistant', text: `Error: ${e.message}`, tools: [] };
    } finally {
      busy = false;
      $('#aiSendBtn').disabled = false;
      drawFeed();
    }
  };

  $('#aiForm').onsubmit = (e) => {
    e.preventDefault();
    sendQuestion($('#aiInput').value);
  };
  $('#aiChips').onclick = (e) => {
    const b = e.target.closest('[data-q]');
    if (b) sendQuestion(b.dataset.q);
  };
  $('#aiClear').onclick = () => {
    aiMessages = [];
    aiCopilot(v);
  };
  feed.onclick = safe(async (e) => {
    const cBtn = e.target.closest('[data-ai-confirm]');
    if (cBtn) {
      const m = aiMessages[Number(cBtn.dataset.aiConfirm)];
      if (!m || !m.pendingAction || m.pendingAction.done) return;
      const res = await api('/ai/confirm', { method: 'POST', body: { token: m.pendingAction.token }, loader: 'Executing action...' });
      m.pendingAction.done = true;
      m.pendingAction.doneMessage = res.message;
      if (res.actionType === 'bill') m.pendingAction.billResult = res.result;
      drawFeed();
      return;
    }
    const xBtn = e.target.closest('[data-ai-cancel]');
    if (xBtn) {
      const m = aiMessages[Number(xBtn.dataset.aiCancel)];
      if (m && m.pendingAction) { m.pendingAction.cancelled = true; drawFeed(); }
      return;
    }
    const pBtn = e.target.closest('[data-ai-print]');
    if (pBtn) {
      const m = aiMessages[Number(pBtn.dataset.aiPrint)];
      if (m && m.pendingAction && m.pendingAction.billResult) invoice(m.pendingAction.billResult);
    }
  });
}

init();
