/* 认证组件：token 管理 + 按需登录/注册弹窗（零依赖，无构建）。
 *
 * 设计口径（按需求）：
 *   - 没有全局登录拦截：大盘/板块/关注/擒龙等所有页面照常浏览，不弹登录；
 *   - 只在触碰「持仓」数据时要求登录：点持仓菜单、点股票池里标了「持仓」的标的；
 *   - 未登录时弹登录/注册框，登录后自动重放刚才被拦下的动作。
 *
 * 两种使用模式（由后端 /api/auth/mode 决定）：
 *   single（默认，单机版）：完全不弹登录框、不显示注册入口，requireLogin 直接放行；
 *   multi（多用户）：维持按需登录与注册开关。
 *
 * 暴露 window.AStockAuth：
 *   token() / setTokens(d) / clear() / isLogin()
 *   mode() / isSingle() / loadMode()
 *   authHeaders()             → {} 或 {Authorization: Bearer ...}
 *   requireLogin(fn)          → 单机或已登录直接 fn()；否则弹窗，登录成功后 fn()
 *   show(mode)                → 手动打开弹窗（mode='login'|'register'；单机模式不弹）
 */
(function () {
  'use strict';
  var KEY = 'astock_auth_v2';
  var _data = null;
  try { _data = JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { _data = null; }

  function save() {
    try {
      if (_data) localStorage.setItem(KEY, JSON.stringify(_data));
      else localStorage.removeItem(KEY);
    } catch (e) { /* 隐私模式禁用 localStorage：退化为内存态 */ }
  }
  function token() { return _data && _data.access_token ? _data.access_token : ''; }
  function isLogin() { return !!token(); }
  function setTokens(d) {
    _data = {
      access_token: d.access_token,
      refresh_token: d.refresh_token,
      user: d.user || null,
      saved_at: Date.now()
    };
    save();
    loadMe(true);
  }
  function clear() { _data = null; save(); loadMe(true); }
  function authHeaders() { return token() ? { 'Authorization': 'Bearer ' + token() } : {}; }
  function user() { return _data && _data.user ? _data.user : null; }
  function notifyChanged() {
    try { window.dispatchEvent(new CustomEvent('astock-auth-changed')); } catch (e) {}
  }

  // ---------- 使用模式（单机 / 多用户）----------
  var SINGLE_FALLBACK = { mode: 'single', required: false,
                          write_guard: false, allow_register: false };
  var MODE = null;                 // null = 尚未拉取，先按保守的多用户等接口返回
  var _modePromise = null;
  var _me = null;
  var _admin = false;
  var _mePromise = null;
  // 以服务端 /api/auth/me 的 role 为准，不信 localStorage 里的 user.role。
  // 单机模式（无多用户概念）视为管理员，操作者即本机所有者。
  function loadMe(force) {
    if (force) _mePromise = null;
    if (_mePromise) return _mePromise;
    // 仅在真正重新查询身份时派发，避免页面监听回调再次 loadMe 形成循环。
    try { window.dispatchEvent(new CustomEvent('astock-role-changed')); } catch (e) {}
    _mePromise = loadMode().then(function () {
      if (isSingle() || !mode()) {
        _me = null;
        _admin = true;
        return true;
      }
      if (!token()) {
        _me = null;
        _admin = false;
        return false;
      }
      return api('/api/auth/me', 'GET').then(function (d) {
        _me = d || null;
        _admin = !!(d && d.role === 'admin');
        return _admin;
      }).catch(function () {
        _me = null;
        _admin = false;
        return false;
      });
    }).then(function (ok) {
      try { window.dispatchEvent(new CustomEvent('astock-role-changed')); } catch (e) {}
      return ok;
    });
    return _mePromise;
  }
  function isAdmin() { return _admin; }
  function me() { return _me; }
  function applyModeUI() {
    if (_modal) {
      var regTab = _modal.querySelector('.auth-tabs button[data-m="register"]');
      if (regTab) regTab.hidden = !(MODE && MODE.allow_register);
      var tabs = _modal.querySelector('.auth-tabs');
      if (tabs) tabs.hidden = !(MODE && MODE.allow_register);
      if (_mode === 'register' && !(MODE && MODE.allow_register)) switchMode('login');
    }
    loadMe(true);
    try { window.dispatchEvent(new CustomEvent('astock-mode-changed')); } catch (e) {}
  }
  function loadMode() {
    if (_modePromise) return _modePromise;
    _modePromise = api('/api/auth/mode', 'GET').then(function (d) {
      MODE = (d && d.mode) ? d : SINGLE_FALLBACK;
      applyModeUI();
      return MODE;
    }).catch(function () {
      // 认证接口未挂载（AUTH_ENABLED=0）或网络异常 → 按单机免登录，不卡住用户
      MODE = SINGLE_FALLBACK;
      applyModeUI();
      return MODE;
    });
    return _modePromise;
  }
  function mode() { return MODE ? MODE.mode : null; }
  function isSingle() { return !!MODE && MODE.mode === 'single'; }

  // 401 自动续期：并发请求共用同一个 refresh，避免重复换票。
  // 成功 → 更新本地 token 并通知宿主刷新右上角/私有数据；
  // 失败 → 清登录态并通知，由调用方提示重新登录。
  var _refreshing = null;
  function refresh() {
    var rt = _data && _data.refresh_token;
    if (!rt) return Promise.reject(new Error('无刷新令牌，请重新登录'));
    if (_refreshing) return _refreshing;
    _refreshing = api('/api/auth/refresh', 'POST', { refresh_token: rt })
      .then(function (d) {
        setTokens(d);
        notifyChanged();
        return d;
      })
      .catch(function (e) {
        clear();
        notifyChanged();
        throw e;
      })
      .then(function (d) { _refreshing = null; return d; },
            function (e) { _refreshing = null; throw e; });
    return _refreshing;
  }

  // ---------- API（直连当前源，带 token）----------
  function api(path, method, body) {
    var headers = { 'Content-Type': 'application/json' };
    var h = authHeaders();
    for (var k in h) headers[k] = h[k];
    return fetch(path, {
      method: method || 'GET', cache: 'no-store', headers: headers,
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return null; }).then(function (p) {
        if (!r.ok) {
          var e = new Error((p && (p.detail || p.message)) || ('HTTP ' + r.status));
          e.status = r.status; throw e;
        }
        // 业务接口统一包 {code,data}，但 /api/auth/* 是扁平返回（登录/注册直接给 token）。
        // 有 data 字段取 data，否则返回整个响应，兼容两套口径。
        if (!p) return null;
        return Object.prototype.hasOwnProperty.call(p, 'data') ? p.data : p;
      });
    });
  }

  // ---------- 弹窗 ----------
  var _pending = null;   // 登录成功后要重放的动作
  var _modal = null;

  function ensureModal() {
    if (_modal && document.body.contains(_modal)) return _modal;
    var wrap = document.createElement('div');
    wrap.className = 'auth-mask';
    wrap.innerHTML = ''
      + '<style>' + css() + '</style>'
      + '<div class="auth-box" role="dialog" aria-modal="true" aria-label="登录或注册">'
      + '  <button class="auth-x" type="button" aria-label="关闭">×</button>'
      + '  <h4 class="auth-title" id="authTitle">登录后查看持仓</h4>'
      + '  <div class="auth-desc" id="authDesc">持仓与自动交易属于个人数据，需要登录才能查看</div>'
      + '  <div class="auth-tabs" role="tablist">'
      + '    <button type="button" data-m="login" class="active" role="tab" aria-selected="true">登录</button>'
      + '    <button type="button" data-m="register" role="tab" aria-selected="false">注册</button>'
      + '  </div>'
      + '  <form id="authForm" autocomplete="on">'
      + '    <label class="auth-field">用户名<input name="username" id="authUser" autocomplete="username" placeholder="用户名" required/></label>'
      + '    <label class="auth-field">密码<input name="password" id="authPass" type="password" autocomplete="current-password" placeholder="请输入密码" required/></label>'
      + '    <div class="auth-msg" id="authMsg"></div>'
      + '    <button type="submit" class="auth-submit" id="authSubmit">登录</button>'
      + '  </form>'
      + '  <div class="auth-foot" id="authFoot"></div>'
      + '</div>';
    document.body.appendChild(wrap);
    _modal = wrap;
    if (MODE) applyModeUI();

    wrap.querySelector('.auth-x').onclick = close;
    wrap.onclick = function (e) { if (e.target === wrap) close(); };
    wrap.querySelectorAll('.auth-tabs button').forEach(function (b) {
      b.onclick = function () { switchMode(b.dataset.m); };
    });
    wrap.querySelector('#authForm').onsubmit = function (e) {
      e.preventDefault(); submit();
    };
    return wrap;
  }

  // ESC 关闭（仅弹窗显示时生效，不干扰页面其他快捷键）
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && _modal && _modal.classList.contains('show')) close();
  });

  var _mode = 'login';
  function switchMode(m) {
    _mode = m;
    var w = ensureModal();
    w.querySelectorAll('.auth-tabs button').forEach(function (b) {
      var on = b.dataset.m === m;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    w.querySelector('#authSubmit').textContent = (m === 'login' ? '登录' : '注册并登录');
    w.querySelector('#authTitle').textContent = (m === 'login' ? '登录后查看持仓' : '创建你的账号');
    w.querySelector('#authDesc').textContent = (m === 'login'
      ? '持仓与自动交易属于个人数据，需要登录才能查看'
      : '注册后即可保存自己的持仓、跟踪方案与自动交易设置');
    w.querySelector('#authPass').placeholder = (m === 'login' ? '请输入密码' : '至少 8 位');
    w.querySelector('#authPass').autocomplete = (m === 'login' ? 'current-password' : 'new-password');
    w.querySelector('#authFoot').textContent = (m === 'login'
      ? ((MODE && MODE.allow_register)
          ? '没有账号？点上方「注册」即可创建'
          : '注册未开放，如需多用户使用请在 .env 设置 AUTH_MODE=multi')
      : '新注册账号为普通用户，仅能查看自己的数据');
    msg('');
  }

  function msg(text, isErr) {
    var el = ensureModal().querySelector('#authMsg');
    el.textContent = text || '';
    el.className = 'auth-msg' + (text ? (isErr ? ' err' : ' ok') : '');
  }

  function show(m) {
    if (!MODE) { loadMode().then(function () { show(m); }); return false; }
    if (isSingle()) return false;          // 单机模式：完全不弹登录/注册框
    var w = ensureModal();
    switchMode(m || 'login');
    w.classList.add('show');
    setTimeout(function () { w.querySelector('#authUser').focus(); }, 30);
    return true;
  }
  function close() {
    if (_modal) _modal.classList.remove('show');
  }

  function submit() {
    var w = ensureModal();
    var u = w.querySelector('#authUser').value.trim();
    var p = w.querySelector('#authPass').value;
    var btn = w.querySelector('#authSubmit');
    if (!u || !p) { msg('请填写用户名和密码', true); return; }
    var label = (_mode === 'login' ? '登录' : '注册并登录');
    btn.disabled = true; btn.textContent = '请稍候…';
    api('/api/auth/' + (_mode === 'login' ? 'login' : 'register'), 'POST',
        { username: u, password: p })
      .then(function (d) {
        setTokens(d);
        btn.disabled = false; btn.textContent = label;
        msg('登录成功', false);
        close();
        // 通知宿主页面：登录态变化，需要按新 owner 重新拉取持仓/盈亏/自选等私有数据。
        notifyChanged();
        var fn = _pending; _pending = null;
        if (fn) setTimeout(fn, 0);
      })
      .catch(function (e) {
        btn.disabled = false; btn.textContent = label;
        msg(e.message || '操作失败，请重试', true);
      });
  }

  function requireLogin(fn) {
    if (!MODE) { loadMode().then(function () { requireLogin(fn); }); return; }
    if (isSingle() || isLogin()) { fn(); return; }
    _pending = fn;
    show('login');
  }

  // 复用页面既有设计语言：变量/圆角/阴影/组件尺寸全部对齐 .modal + .tabs + .mf input，
  // 深浅主题（html[data-theme]）由 CSS 变量自动跟随，不再自己写死配色。
  function css() {
    return ''
      + '.auth-mask{position:fixed;inset:0;background:rgba(6,9,14,.72);display:none;align-items:center;'
      +   'justify-content:center;z-index:99999;backdrop-filter:blur(2px)}'
      + '.auth-mask.show{display:flex}'
      + '.auth-box [hidden]{display:none!important}'
      + '.auth-box{background:var(--panel);border:1px solid var(--line);border-radius:12px;'
      +   'padding:20px 22px;width:min(430px,92vw);max-width:92vw;box-shadow:0 18px 60px rgba(0,0,0,.55);'
      +   'color:var(--text);position:relative;font-family:inherit}'
      + '.auth-x{position:absolute;top:12px;right:12px;width:24px;height:24px;line-height:22px;padding:0;'
      +   'border-radius:6px;border:1px solid var(--line);background:var(--panel2);color:var(--muted);'
      +   'font-size:15px;cursor:pointer;text-align:center}'
      + '.auth-x:hover{color:var(--text);border-color:var(--accent)}'
      + '.auth-title{margin:0 0 4px;font-size:15px;padding-right:26px;font-weight:600;line-height:1.4}'
      + '.auth-desc{font-size:12px;color:var(--muted);margin-bottom:14px;line-height:1.6}'
      + '.auth-tabs{display:flex;gap:6px;margin-bottom:14px}'
      + '.auth-tabs[hidden],.auth-tabs button[hidden]{display:none}'
      + '.auth-tabs button{flex:1;background:transparent;border:1px solid transparent;color:var(--muted);'
      +   'padding:7px 18px;border-radius:8px;cursor:pointer;font-size:14px}'
      + '.auth-tabs button:hover{color:var(--text);background:var(--panel2)}'
      + '.auth-tabs button.active{color:#fff;background:var(--accent);border-color:transparent;'
      +   'box-shadow:0 2px 10px rgba(77,141,255,.35)}'
      + '.auth-field{display:flex;flex-direction:column;gap:5px;margin-bottom:11px;font-size:12px;color:var(--muted)}'
      + '.auth-box input{background:var(--panel2);border:1px solid var(--line);color:var(--text);'
      +   'border-radius:8px;padding:8px 10px;font-size:13px;outline:none;width:100%;box-sizing:border-box}'
      + '.auth-box input::placeholder{color:var(--muted);opacity:.75}'
      + '.auth-box input:focus{border-color:var(--accent)}'
      + '.auth-msg{min-height:16px;font-size:12px;margin:2px 0 6px;color:var(--muted)}'
      + '.auth-msg.err{color:var(--up,#e74c3c)}.auth-msg.ok{color:var(--down,#2ecc71)}'
      + '.auth-submit{width:100%;padding:9px 18px;border-radius:8px;font-size:14px;cursor:pointer;'
      +   'background:var(--accent);border:1px solid transparent;color:#fff;font-weight:600}'
      + '.auth-submit:hover:not(:disabled){filter:brightness(1.12)}'
      + '.auth-submit:disabled{opacity:.6;cursor:wait}'
      + '.auth-foot{margin-top:14px;text-align:center;font-size:11px;color:var(--muted)}';
  }

  window.AStockAuth = {
    token: token, setTokens: setTokens, clear: clear, isLogin: isLogin,
    mode: mode, isSingle: isSingle, loadMode: loadMode,
    isAdmin: isAdmin, me: me, loadMe: loadMe,
    user: user, authHeaders: authHeaders, api: api, refresh: refresh,
    requireLogin: requireLogin, show: show, close: close
  };
  loadMode();
})();
