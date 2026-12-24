/* =======================================================================
   GBF 控制台 —— 前端（vanilla JS，無框架、無 build step、可離線執行）
   規格來源：webui/API.md（唯一契約）。
   - 不使用 eval／new Function；動態文字一律 textContent（不用 innerHTML）。
   - 畫面數字全部來自 GET /api/state 與 SSE 的 state 事件，前端不自行累加。
   ======================================================================= */
(() => {
  'use strict';

  /* ------------------------------------------------------------------
     常數
     ------------------------------------------------------------------ */
  const TOKEN_KEY = 'gbf_token';           // token 存在 sessionStorage
  const START_OPTIONS_KEY = 'gbf_start_options_v1';  // 控制頁執行選項存在 localStorage
  const MAX_LOG_LINES = 5000;              // DOM 最多保留幾行日誌
  const FETCH_LOG_LIMIT = 1000;            // 首次載入要向後端要幾行
  const RECONNECT_MIN_MS = 1000;           // SSE 自管重連的最短間隔
  const RECONNECT_MAX_MS = 5000;           // 最長間隔
  const FALLBACK_AFTER_MS = 20000;         // 連續失敗超過 20 秒 → 啟用輪詢備援
  const FALLBACK_POLL_MS = 3000;           // 備援輪詢間隔
  const TABS = ['control', 'log', 'config', 'help'];
  const NO_DATA = '—';

  // 後端未知 phase 的 fallback 標籤（未知時直接顯示原始字串，不會爆掉）
  const PHASE_LABELS = {
    idle: '閒置', starting: '啟動中', chrome: '開啟／連線 Chrome',
    cleanup: '開場清理未確認バトル', list: '救援依頼一覧', refresh: '更新列表',
    pick: '挑選候選卡', party: '編成／サポーター', battle: '戰鬥中',
    wait_ready: '等戰鬥可出招', result: '結算', unclaimed: '清理未確認バトル',
    rest: '休息中', one_cycle: '單次／循環：FULL AUTO → TURN 2 → 撤退 → Next', paused: '已暫停',
    stopping: '停止中', stopped: '已停止',
    error: '異常結束'
  };

  /* ------------------------------------------------------------------
     小工具
     ------------------------------------------------------------------ */
  const $ = (id) => document.getElementById(id);

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function setText(node, text) {
    if (!node) return;
    node.textContent = (text === undefined || text === null) ? '' : String(text);
  }

  function pad2(n) { return String(n).padStart(2, '0'); }

  const isNum = (v) => typeof v === 'number' && Number.isFinite(v);

  // Unix 秒 → HH:MM:SS
  function clockOf(ts) {
    if (!isNum(ts)) return NO_DATA;
    const d = new Date(ts * 1000);
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
  }

  // 秒數 → mm:ss（倒數用；負數加減號）
  function mmss(sec) {
    if (!isNum(sec)) return NO_DATA;
    const neg = sec < 0;
    let s = Math.floor(Math.abs(sec));
    const m = Math.floor(s / 60);
    s = s % 60;
    return (neg ? '-' : '') + pad2(m) + ':' + pad2(s);
  }

  // 秒數 → 中文長度（給「已執行」這種地方用）
  function durText(sec) {
    if (!isNum(sec)) return NO_DATA;
    let s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600); s -= h * 3600;
    const m = Math.floor(s / 60); s -= m * 60;
    if (h > 0) return h + ' 小時 ' + m + ' 分';
    if (m > 0) return m + ' 分 ' + s + ' 秒';
    return s + ' 秒';
  }

  function yn(v) { return v ? '是' : '否'; }

  // 時間值：可能是 Unix 秒、毫秒或已經是字串
  function anyTimeText(v) {
    if (v === null || v === undefined || v === '') return NO_DATA;
    if (isNum(v)) return clockOf(v > 1e12 ? v / 1000 : v);
    return String(v);
  }

  function firstOf(obj, keys) {
    if (!obj || typeof obj !== 'object') return null;
    for (const k of keys) {
      const v = obj[k];
      if (v !== undefined && v !== null && v !== '') return v;
    }
    return null;
  }

  function errText(err) {
    if (err && err.status) return err.message || ('HTTP ' + err.status);
    if (err && err.message) return err.message;
    return String(err);
  }

  function toast(text, kind, ms) {
    const host = $('toasts');
    if (!host) return;
    const node = el('div', 'toast ' + (kind || ''), text);
    host.appendChild(node);
    setTimeout(() => {
      node.classList.add('out');
      setTimeout(() => node.remove(), 300);
    }, ms || 4200);
  }

  function setMsg(id, text, kind) {
    const node = $(id);
    if (!node) return;
    node.className = 'msg ' + (kind || '');
    setText(node, text || '');
  }

  /* ------------------------------------------------------------------
     token（query string → sessionStorage）
     ------------------------------------------------------------------ */
  let token = null;
  try { token = sessionStorage.getItem(TOKEN_KEY); } catch (e) { token = null; }
  try {
    // 網址有 ?t= 就寫回 sessionStorage（以網址為準）
    const q = new URLSearchParams(location.search).get('t');
    if (q) {
      token = q;
      try { sessionStorage.setItem(TOKEN_KEY, q); } catch (e) { /* 無痕模式可能失敗 */ }
    }
  } catch (e) { /* URLSearchParams 不可用時就沿用 sessionStorage 的值 */ }

  let tokenState = token ? 'ok' : 'missing';   // ok | missing | bad

  const GATE_TEXT = {
    missing: '沒有偵測到存取 token。請用啟動時印出的完整網址開啟（結尾要有 ?t=…），不要直接開 http://127.0.0.1:<port>/。',
    bad: '存取 token 已被拒絕（401）。請用啟動時印出的完整網址重新開啟本頁面。',
    ok: ''
  };

  function renderGate() {
    const box = $('gate');
    if (!box) return;
    const text = GATE_TEXT[tokenState] || '';
    if (!text) {
      box.hidden = true;
      setText($('gate-text'), '');
      return;
    }
    box.hidden = false;
    box.className = 'gate ' + (tokenState === 'bad' ? 'gate-bad' : 'gate-warn');
    setText($('gate-text'), text);
  }

  function setTokenState(next) {
    if (tokenState === next) return;
    tokenState = next;
    renderGate();
    renderButtons(app.state);
    if (next !== 'ok') connSet('bad', next === 'bad' ? 'token 被拒絕' : '缺少 token');
  }

  /* ------------------------------------------------------------------
     API 呼叫（fetch + X-GBF-Token）
     ------------------------------------------------------------------ */
  class ApiError extends Error {
    constructor(status, payload) {
      const msg = (payload && typeof payload === 'object' && payload.error) ? String(payload.error) : ('HTTP ' + status);
      super(msg);
      this.name = 'ApiError';
      this.status = status;
      this.payload = (payload && typeof payload === 'object') ? payload : {};
    }
  }

  async function api(path, opts) {
    opts = opts || {};
    let url;
    try {
      url = new URL(path, location.origin);
    } catch (e) {
      throw new Error('網址不合法：' + path);
    }
    if (opts.query) {
      for (const key of Object.keys(opts.query)) {
        const v = opts.query[key];
        if (v !== undefined && v !== null && v !== '') url.searchParams.set(key, String(v));
      }
    }
    const headers = {};
    if (token) headers['X-GBF-Token'] = token;
    const init = { method: opts.method || 'GET', headers, cache: 'no-store' };
    if (opts.body !== undefined && opts.body !== null) {
      headers['Content-Type'] = 'application/json; charset=utf-8';
      init.body = JSON.stringify(opts.body);
    }

    let res;
    try {
      res = await fetch(url.toString(), init);
    } catch (e) {
      throw new Error('無法連線到後端（' + (e && e.message ? e.message : '網路錯誤') + '）');
    }

    let data = null;
    const ctype = res.headers.get('content-type') || '';
    if (ctype.indexOf('application/json') >= 0) {
      try { data = await res.json(); } catch (e) { data = null; }
    } else {
      try { data = await res.text(); } catch (e) { data = null; }
    }

    if (res.status === 401) {
      setTokenState('bad');
      throw new ApiError(401, data);
    }
    if (!res.ok) throw new ApiError(res.status, data);
    if (data && typeof data === 'object' && data.ok === false) {
      throw new ApiError(res.status, data);
    }
    return data;
  }

  /* ------------------------------------------------------------------
     全域狀態（state 是唯一來源）
     ------------------------------------------------------------------ */
  const app = {
    state: null,          // 最後一份 GET /api/state（或 SSE state）
    clockOffset: 0,       // 伺服器時間 - 本機時間（秒）
    activeTab: 'control',
    pending: new Set(),   // 進行中的動作（避免連點）
    restBase: null        // 沒有 rest_until 時的本地倒數基準
  };

  function serverNow() { return Date.now() / 1000 + app.clockOffset; }

  function applyState(state) {
    if (!state || typeof state !== 'object') return;
    app.state = state;
    if (isNum(state.now)) app.clockOffset = state.now - Date.now() / 1000;

    setText($('tb-server'), state.server && state.server.url ? state.server.url : '本機 Web UI');
    renderPhase(state);
    renderButtons(state);
    renderStats(state);
    renderStop(state);
    renderTrail(state);
    renderConfigStatus(state);
    tick();
  }

  async function refreshState() {
    const d = await api('/api/state');
    applyState(d);
    return d;
  }

  /* ------------------------------------------------------------------
     頂端狀態列與狀態燈
     ------------------------------------------------------------------ */
  function phaseLabel(session) {
    if (!session) return '閒置';
    if (session.phase_label) return String(session.phase_label);
    if (session.phase && PHASE_LABELS[session.phase]) return PHASE_LABELS[session.phase];
    if (session.phase) return String(session.phase);   // 未知 phase：直接顯示
    return '閒置';
  }

  // 綠＝執行中／黃＝暫停或停止中／灰＝閒置／紅＝異常
  function sessionTone(session) {
    if (!session) return 'idle';
    if (session.phase === 'error') return 'err';
    if (session.running) {
      if (session.stop_requested || session.paused || session.phase === 'paused' || session.phase === 'stopping') return 'warn';
      return 'ok';
    }
    if (session.phase === 'stopping') return 'warn';
    return 'idle';
  }

  function renderPhase(state) {
    const session = state.session || {};
    const label = phaseLabel(session);
    const tone = sessionTone(session);
    setText($('tb-phase'), label);
    setText($('st-phase'), label);
    const lightCls = 'light light-' + tone;
    const tb = $('tb-light'), st = $('st-light');
    if (tb) tb.className = lightCls;
    if (st) st.className = lightCls;
  }

  function renderButtons(state) {
    const session = (state && state.session) || {};
    const running = !!session.running;
    const stopping = !!session.stop_requested;
    const paused = !!session.paused;
    const ready = tokenState === 'ok';

    const btnStart = $('btn-start');
    const btnSafe = $('btn-stop-safe');
    const btnNow = $('btn-stop-now');
    const btnPause = $('btn-pause');
    const presetSelect = $('opt-assist-preset');
    const btnOneCycle = $('btn-one-cycle');
    const btnOneCycleLoop = $('btn-one-cycle-loop');
    const startBusy = app.pending.has('start') || app.pending.has('one-cycle');

    if (btnStart) btnStart.disabled = !ready || running || startBusy;
    if (btnOneCycle) btnOneCycle.disabled = !ready || running || startBusy;
    if (btnOneCycleLoop) btnOneCycleLoop.disabled = !ready || running || startBusy;
    if (presetSelect) presetSelect.disabled = !ready || running || app.pending.has('start');
    if (btnSafe) btnSafe.disabled = !ready || !running || stopping || app.pending.has('stop');
    if (btnNow) btnNow.disabled = !ready || !running || app.pending.has('stop-now');
    if (btnPause) {
      btnPause.disabled = !ready || !running || stopping || app.pending.has('pause');
      btnPause.textContent = paused ? '恢復' : '暫停';
      btnPause.classList.toggle('on', paused);
    }
  }

  function renderStats(state) {
    const session = state.session || {};
    const stats = state.stats || {};
    const chrome_ = state.chrome || {};
    const running = !!session.running;

    let runState;
    if (running && session.stop_requested) runState = '停止中…';
    else if (running && session.paused) runState = '已暫停（下一輪起不再送出輸入）';
    else if (running) runState = '執行中';
    else if (session.phase === 'error') runState = '異常結束';
    else if (session.started_at) runState = '已停止';
    else runState = '尚未執行';
    if (!running && session.reason) runState += '（' + session.reason + '）';
    setText($('st-run-state'), runState);

    const done = isNum(stats.battles_done) ? stats.battles_done : null;
    const cap = isNum(stats.max_battles) ? stats.max_battles : 0;
    setText($('st-battles'), done === null ? NO_DATA : (done + ' ／ ' + (cap === 0 ? '不限' : cap)));
    setText($('st-preset'), presetText(state.options));

    setText($('st-turn'), stats.turn ? String(stats.turn) : NO_DATA);
    setText($('st-candidate'), candidateText(stats.candidate));
    setText($('st-cards-seen'), isNum(stats.cards_seen) ? stats.cards_seen + ' 張' : NO_DATA);

    const polls = stats.polls_last, reads = stats.text_reads_last;
    setText($('st-polls'),
      (isNum(polls) || isNum(reads))
        ? (isNum(polls) ? polls : NO_DATA) + ' ／ ' + (isNum(reads) ? reads : NO_DATA) + ' 次'
        : NO_DATA);

    setText($('st-anim-skips'), isNum(stats.anim_skips_last) ? stats.anim_skips_last + ' 次' : NO_DATA);
    setText($('st-streak'),
      isNum(stats.error_streak) || isNum(stats.offpage_streak)
        ? (isNum(stats.error_streak) ? stats.error_streak : 0) + ' ／ ' + (isNum(stats.offpage_streak) ? stats.offpage_streak : 0)
        : '0 ／ 0');

    setText($('st-last-action'), actionText(stats.last_action));
    const lastErr = stats.last_error;
    const errNode = $('st-last-error');
    if (lastErr) {
      setText(errNode, clockOf(lastErr.time) + '　' + (lastErr.text || ''));
      if (errNode) errNode.className = 'stat-v err';
    } else {
      setText(errNode, NO_DATA);
      if (errNode) errNode.className = 'stat-v';
    }

    setText($('st-opts'), optionsSummary(state.options));

    if (chrome_.connected) {
      setText($('st-chrome-conn'), '已連線');
      const node = $('st-chrome-conn');
      if (node) node.className = 'stat-v ok';
    } else {
      setText($('st-chrome-conn'), running ? '未連線' : '未連線（可能尚未啟動）');
      const node = $('st-chrome-conn');
      if (node) node.className = 'stat-v';
    }
    setText($('st-chrome-port'), chrome_.port === null || chrome_.port === undefined ? NO_DATA : String(chrome_.port));
    setText($('st-chrome-title'), chrome_.title || NO_DATA);
    setText($('st-chrome-url'), chrome_.url || NO_DATA);
    setText($('st-chrome-profile'), chrome_.profile || NO_DATA);
  }

  function candidateText(c) {
    if (!c || typeof c !== 'object') return NO_DATA;
    const parts = [];
    if (c.i !== undefined && c.i !== null) parts.push('#' + c.i);
    if (c.count !== undefined && c.count !== null) parts.push('人數 ' + c.count);
    if (isNum(c.hp)) parts.push('HP ' + c.hp + '%');
    if (c.time) parts.push('剩 ' + c.time);
    if (c.request) parts.push(String(c.request));
    return parts.length ? parts.join('　') : NO_DATA;
  }

  function actionText(a) {
    if (!a || typeof a !== 'object') return NO_DATA;
    const when = a.t !== undefined ? a.t : a.time;
    const what = a.a !== undefined ? a.a : a.action;
    const bits = [];
    if (when !== undefined && when !== null) {
      bits.push(isNum(when) ? (when > 1e12 ? clockOf(when / 1000) : clockOf(when)) : String(when));
    }
    if (what !== undefined && what !== null) bits.push(String(what));
    // 其餘欄位（例如座標、延遲）用 JSON 形式補在後面
    const rest = {};
    for (const k of Object.keys(a)) {
      if (k === 't' || k === 'time' || k === 'a' || k === 'action') continue;
      rest[k] = a[k];
    }
    if (Object.keys(rest).length) {
      try { bits.push(JSON.stringify(rest)); } catch (e) { /* 有循環參考就略過 */ }
    }
    return bits.length ? bits.join('　') : NO_DATA;
  }

  function optionsSummary(o) {
    if (!o || typeof o !== 'object') return NO_DATA;
    const cap = isNum(o.max_battles) ? o.max_battles : '?';
    return [
      '救援設定=' + (o.assist_preset === undefined || o.assist_preset === null ? '?' : o.assist_preset),
      'dry=' + yn(o.dry),
      'max_battles=' + cap + (Number(o.max_battles) === 0 ? '（不限）' : ''),
      'no_cleanup=' + yn(o.no_cleanup),
      'skip_cutin=' + yn(o.skip_cutin),
      'port=' + (o.port === null || o.port === undefined ? '自動' : o.port),
      'list_url=' + (o.list_url ? o.list_url : '自動'),
      'keep_chrome=' + yn(o.keep_chrome),
      'notify=' + yn(o.notify)
    ].join('　');
  }

  function presetText(o) {
    if (!o || typeof o !== 'object' || o.assist_preset === undefined || o.assist_preset === null) {
      return NO_DATA;
    }
    const n = Number(o.assist_preset);
    if (![1, 2, 3, 4].includes(n)) return NO_DATA;
    return n === 1 ? '救援設定 1（第一張直接進）' : '救援設定 ' + n + '（Raid 名稱／HP／人數）';
  }

  function renderTrail(state) {
    const list = $('st-trail');
    if (!list) return;
    const trail = (state.stats && Array.isArray(state.stats.trail)) ? state.stats.trail : [];
    clearNode(list);
    const start = Math.max(0, trail.length - 20);
    for (let i = trail.length - 1; i >= start; i--) {   // 最新的在上面
      const item = trail[i];
      const li = el('li');
      if (item && typeof item === 'object') {
        const when = item.t !== undefined ? item.t : item.time;
        if (when !== undefined && when !== null) {
          li.appendChild(el('span', 'trail-t', isNum(when) ? clockOf(when > 1e12 ? when / 1000 : when) : String(when)));
        }
        li.appendChild(el('span', null, actionText(item)));
      } else {
        li.appendChild(el('span', null, String(item)));
      }
      list.appendChild(li);
    }
  }

  function renderStop(state) {
    const card = $('stop-card');
    const host = $('stop-kv');
    if (!card || !host) return;
    const stop = state.stop;
    if (!stop || typeof stop !== 'object') {
      card.hidden = true;
      clearNode(host);
      return;
    }
    card.hidden = false;
    clearNode(host);

    const rows = [
      ['類型（kind）', firstOf(stop, ['kind', 'type', 'mode'])],
      ['時間', firstOf(stop, ['time', 'ts', 'timestamp', 'stopped_at', 'at'])],
      ['原因', firstOf(stop, ['reason', 'text', 'message', 'why'])],
      ['網址', firstOf(stop, ['url', 'page_url', 'href'])],
      ['標題', firstOf(stop, ['title', 'page_title'])],
      ['截圖檔名', firstOf(stop, ['screenshot', 'screenshot_path', 'shot', 'png'])],
      ['JSON 檔名', firstOf(stop, ['json', 'json_path', 'path', 'file'])]
    ];
    for (const row of rows) {
      const v = row[1];
      if (v === null || v === undefined) continue;
      host.appendChild(el('dt', null, row[0]));
      host.appendChild(el('dd', null, (row[0] === '時間') ? anyTimeText(v) : String(v)));
    }

    // 其他沒列到的欄位（後端格式可能擴充）以 JSON 形式補上，方便對照
    const known = new Set(['kind', 'type', 'mode', 'time', 'ts', 'timestamp', 'stopped_at', 'at',
      'reason', 'text', 'message', 'why', 'url', 'page_url', 'href', 'title', 'page_title',
      'screenshot', 'screenshot_path', 'shot', 'png', 'json', 'json_path', 'path', 'file']);
    const extra = {};
    for (const k of Object.keys(stop)) if (!known.has(k)) extra[k] = stop[k];
    if (Object.keys(extra).length) {
      host.appendChild(el('dt', null, '其他欄位'));
      let dump = '';
      try { dump = JSON.stringify(extra, null, 1); } catch (e) { dump = '（無法序列化）'; }
      host.appendChild(el('dd', null, dump));
    }
    if (!host.childElementCount) {
      host.appendChild(el('dt', null, '內容'));
      host.appendChild(el('dd', null, '後端回報了停止現場，但沒有可顯示的欄位。'));
    }
  }

  /* ------------------------------------------------------------------
     每秒更新：休息倒數、階段／執行時間
     ------------------------------------------------------------------ */
  function tick() {
    const state = app.state;
    if (!state) return;
    const session = state.session || {};
    const stats = state.stats || {};

    if (isNum(session.phase_since)) {
      setText($('st-phase-elapsed'), '（' + durText(serverNow() - session.phase_since) + '）');
    } else {
      setText($('st-phase-elapsed'), '');
    }

    if (isNum(session.started_at)) {
      const end = isNum(session.finished_at) ? session.finished_at : serverNow();
      const extra = session.running ? '' : '（已結束）';
      setText($('st-run-elapsed'), '已執行 ' + durText(end - session.started_at) + extra);
    } else {
      setText($('st-run-elapsed'), NO_DATA);
    }

    if (state.server && isNum(state.server.started_at)) {
      setText($('tb-uptime'), '伺服器運作 ' + durText(serverNow() - state.server.started_at));
    } else if (state.server && isNum(state.server.uptime)) {
      setText($('tb-uptime'), '伺服器運作 ' + durText(state.server.uptime));
    } else {
      setText($('tb-uptime'), '');
    }

    if (isNum(session.started_at) && isNum(session.phase_since)) {
      setText($('tb-elapsed'), '本次執行 ' + durText((isNum(session.finished_at) ? session.finished_at : serverNow()) - session.started_at));
    } else {
      setText($('tb-elapsed'), '');
    }

    renderRest(stats);
  }

  function renderRest(stats) {
    const node = $('st-rest');
    if (!node) return;
    let left = null;
    if (isNum(stats.rest_until)) {
      left = stats.rest_until - serverNow();
    } else if (isNum(stats.rest_remaining)) {
      // 只給了剩餘秒數：以收到 state 的時間為基準自己往下扣
      if (!app.restBase || app.restBase.value !== stats.rest_remaining) {
        app.restBase = { value: stats.rest_remaining, at: serverNow() };
      }
      left = stats.rest_remaining - (serverNow() - app.restBase.at);
    } else {
      app.restBase = null;
    }

    if (left === null) {
      setText(node, NO_DATA);
      if (node) node.className = 'stat-v mono';
      return;
    }
    const total = isNum(stats.rest_total) ? '（共 ' + Math.round(stats.rest_total) + ' 秒）' : '';
    if (left <= 0) {
      setText(node, '00:00' + total);
      if (node) node.className = 'stat-v mono';
    } else {
      setText(node, mmss(left) + total);
      if (node) node.className = 'stat-v mono warn';
    }
  }

  /* ------------------------------------------------------------------
     SSE（EventSource）+ 輪詢備援
     ------------------------------------------------------------------ */
  const conn = {
    es: null,
    retry: 0,
    failSince: 0,
    reconnectTimer: null,
    watchTimer: null,
    pollTimer: null,
    status: 'connecting'
  };

  function connSet(status, text) {
    conn.status = status;
    const light = $('tb-conn');
    const label = $('tb-conn-text');
    if (light) {
      if (status === 'online') light.className = 'light light-ok';
      else if (status === 'wait' || status === 'poll') light.className = 'light light-warn blink';
      else if (status === 'bad') light.className = 'light light-err';
      else light.className = 'light light-conn blink';
    }
    setText(label, text || '');
  }

  function sseUrl() {
    return '/api/events?t=' + encodeURIComponent(token || '') + '&since=' + (log.maxSeq || 0);
  }

  function closeSSE() {
    if (conn.es) {
      try { conn.es.close(); } catch (e) { /* 已經關了就忽略 */ }
      conn.es = null;
    }
  }

  function connectSSE() {
    closeSSE();
    if (tokenState !== 'ok') { connSet('bad', tokenState === 'bad' ? 'token 被拒絕' : '缺少 token'); return; }
    if (typeof EventSource !== 'function') { connSet('bad', '瀏覽器不支援 SSE'); return; }

    connSet(conn.retry === 0 ? 'connecting' : 'wait', conn.retry === 0 ? '連線中…' : '連線中斷，重連中…');

    let es;
    try {
      es = new EventSource(sseUrl());
    } catch (e) {
      scheduleReconnect();
      return;
    }
    conn.es = es;

    es.addEventListener('open', () => {
      conn.retry = 0;
      conn.failSince = 0;
      stopFallbackWatch();
      connSet('online', '已連線（SSE 即時）');
    });

    es.addEventListener('state', (ev) => {
      let data = null;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      applyState(data);
    });

    es.addEventListener('log', (ev) => {
      let data = null;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      if (logAppend(data)) {
        logFlushNew(log.lines[log.lines.length - 1]);
        updateLogStats();
      }
    });

    es.addEventListener('ping', () => { /* 心跳：EventSource 活著就不用做事 */ });

    es.addEventListener('error', () => {
      closeSSE();
      startFallbackWatch();
      scheduleReconnect();
    });
  }

  function scheduleReconnect() {
    if (tokenState !== 'ok') { connSet('bad', tokenState === 'bad' ? 'token 被拒絕' : '缺少 token'); return; }
    if (!conn.failSince) conn.failSince = Date.now();
    conn.retry += 1;
    const delay = Math.min(RECONNECT_MIN_MS + conn.retry * 800, RECONNECT_MAX_MS);
    connSet('wait', '連線中斷，重連中…');
    if (conn.reconnectTimer) return;
    conn.reconnectTimer = setTimeout(() => {
      conn.reconnectTimer = null;
      if (tokenState === 'ok') connectSSE();
    }, delay);
  }

  // 連續失敗超過 20 秒 → 改用每 3 秒輪詢 GET /api/state 當備援
  function startFallbackWatch() {
    if (conn.watchTimer) return;
    conn.watchTimer = setInterval(() => {
      if (conn.es && conn.es.readyState === 1) { stopFallbackWatch(); return; }
      if (conn.failSince && (Date.now() - conn.failSince) > FALLBACK_AFTER_MS) startPolling();
    }, 1000);
  }

  function startPolling() {
    if (conn.pollTimer) return;
    connSet('poll', 'SSE 中斷，改用輪詢備援（每 3 秒）');
    conn.pollTimer = setInterval(async () => {
      if (conn.es && conn.es.readyState === 1) { stopFallbackWatch(); return; }
      try {
        await refreshState();
      } catch (e) {
        if (e instanceof ApiError && e.status === 401) stopFallbackWatch();
      }
    }, FALLBACK_POLL_MS);
  }

  function stopFallbackWatch() {
    if (conn.watchTimer) { clearInterval(conn.watchTimer); conn.watchTimer = null; }
    if (conn.pollTimer) { clearInterval(conn.pollTimer); conn.pollTimer = null; }
    if (conn.reconnectTimer) { clearTimeout(conn.reconnectTimer); conn.reconnectTimer = null; }
  }

  /* ------------------------------------------------------------------
     控制頁：動作
     ------------------------------------------------------------------ */
  function startOptionFields() {
    const form = $('start-form');
    const fields = form ? Array.from(form.querySelectorAll('input[id], select[id], textarea[id]')) : [];
    const targetUrl = $('one-cycle-url');
    if (targetUrl) fields.push(targetUrl);
    return fields;
  }

  function saveStartOptions() {
    const data = {};
    for (const f of startOptionFields()) {
      data[f.id] = f.type === 'checkbox' ? !!f.checked : String(f.value);
    }
    if (!Object.keys(data).length) return;
    try {
      localStorage.setItem(START_OPTIONS_KEY, JSON.stringify(data));
    } catch (e) { /* 無痕或 localStorage 被停用時，照常使用預設值 */ }
  }

  function restoreStartOptions() {
    let data = null;
    try {
      data = JSON.parse(localStorage.getItem(START_OPTIONS_KEY) || 'null');
    } catch (e) { /* 壞掉的資料就沿用 HTML 預設值 */ }
    if (!data || typeof data !== 'object') return;
    for (const f of startOptionFields()) {
      if (!Object.prototype.hasOwnProperty.call(data, f.id)) continue;
      const value = data[f.id];
      if (f.type === 'checkbox') {
        if (typeof value === 'boolean') f.checked = value;
      } else if (f.tagName === 'SELECT') {
        if (Array.from(f.options).some((opt) => opt.value === String(value))) {
          f.value = String(value);
        }
      } else if (typeof value === 'string' || typeof value === 'number') {
        f.value = String(value);
      }
    }
  }

  function wireStartOptionPersistence() {
    restoreStartOptions();
    const form = $('start-form');
    for (const node of [form, $('one-cycle-url')]) {
      if (!node) continue;
      node.addEventListener('change', saveStartOptions);
      node.addEventListener('input', saveStartOptions);
    }
  }

  function readOneCycleUrl() {
    const input = $('one-cycle-url');
    if (!input) return { error: '找不到「目標網址」欄位。' };
    const raw = input.value.trim();
    let parsed;
    try {
      parsed = new URL(raw);
    } catch (e) {
      return { error: '「目標網址」格式不正確。' };
    }
    if (parsed.protocol !== 'https:' || parsed.hostname !== 'game.granbluefantasy.jp'
        || (parsed.pathname !== '/' && parsed.pathname !== '') || parsed.search
        || parsed.username || parsed.password || parsed.port) {
      return { error: '「目標網址」只接受 https://game.granbluefantasy.jp/#quest/supporter/<關卡ID>/<難度>。' };
    }
    const match = /^#quest\/supporter\/(\d+)\/(\d+)\/?$/.exec(parsed.hash);
    if (!match) {
      return { error: '「目標網址」路徑必須是 #quest/supporter/<關卡ID>/<難度>（數字）。' };
    }
    return {
      value: 'https://game.granbluefantasy.jp/#quest/supporter/' + match[1] + '/' + match[2]
    };
  }

  function readStartForm() {
    const maxBattlesRaw = $('opt-max-battles').value.trim();
    const maxBattles = maxBattlesRaw === '' ? 0 : Number(maxBattlesRaw);
    const portRaw = $('opt-port').value.trim();
    const port = portRaw === '' ? null : Number(portRaw);
    const listUrlRaw = $('opt-list-url').value.trim();
    const assistPreset = Number($('opt-assist-preset').value);

    if (!Number.isInteger(maxBattles) || maxBattles < 0) {
      return { error: '「最多場數」必須是 0 或正整數（0 = 不限）。' };
    }
    if (port !== null && (!Number.isInteger(port) || port < 1 || port > 65535)) {
      return { error: '「debug port」必須是 1–65535 的整數，或留空。' };
    }
    if (listUrlRaw && !/^https?:\/\//i.test(listUrlRaw)) {
      return { error: '「列表 URL」必須是 http(s):// 開頭的網址，或留空。' };
    }
    if (![1, 2, 3, 4].includes(assistPreset)) {
      return { error: '「救援設定」只能是 1、2、3 或 4。' };
    }
    return {
      values: {
        assist_preset: assistPreset,
        dry: $('opt-dry').checked,
        max_battles: maxBattles,
        no_cleanup: $('opt-no-cleanup').checked,
        skip_cutin: $('opt-skip-cutin').checked,
        port: port,
        list_url: listUrlRaw || null,
        keep_chrome: $('opt-keep-chrome').checked,
        notify: $('opt-notify').checked
      }
    };
  }

  async function withPending(key, fn) {
    if (app.pending.has(key)) return;
    app.pending.add(key);
    renderButtons(app.state);
    try {
      await fn();
    } catch (err) {
      setMsg('control-msg', errText(err), 'err');
      toast(errText(err), 'err');
    } finally {
      app.pending.delete(key);
      renderButtons(app.state);
    }
  }

  function wireControl() {
    const btnStart = $('btn-start');
    const btnSafe = $('btn-stop-safe');
    const btnNow = $('btn-stop-now');
    const btnPause = $('btn-pause');
    const btnTargets = $('btn-targets');
    const form = $('start-form');

    // 在輸入框按 Enter 不應該重新載入頁面
    if (form) form.addEventListener('submit', (ev) => { ev.preventDefault(); });

    if (btnStart) btnStart.addEventListener('click', () => {
      const form = readStartForm();
      if (form.error) { setMsg('control-msg', form.error, 'err'); return; }
      saveStartOptions();        // 也記住程式設定（不一定會觸發 change 事件）的欄位值
      withPending('start', async () => {
        setMsg('control-msg', '已送出開始指令，等待後端回應…', '');
        const res = await api('/api/start', { method: 'POST', body: form.values });
        setMsg('control-msg', '已開始（started_at ' + anyTimeText(res && res.started_at) + '）。', 'ok');
        await refreshState();
      });
    });

    function submitOneCycle(loop) {
      if (app.pending.has('one-cycle') || app.pending.has('start')) return;
      const target = readOneCycleUrl();
      if (target.error) {
        setMsg('one-cycle-msg', target.error, 'err');
        return;
      }
      const urlInput = $('one-cycle-url');
      if (urlInput) urlInput.value = target.value;
      saveStartOptions();
      app.pending.add('one-cycle');
      renderButtons(app.state);
      setMsg('one-cycle-msg',
        loop ? '已送出循環流程指令，等待後端…' : '已送出單次流程指令，等待後端…', '');
      (async () => {
        try {
          await api('/api/one_cycle', {
            method: 'POST', body: { loop: !!loop, url: target.value }
          });
          setMsg('one-cycle-msg',
            (loop ? '已開始循環：每輪 FULL AUTO 到 TURN 2 → 撤退 → Next，再回目標網址繼續，按停止可結束。'
                  : '已開始：進場 → FULL AUTO 到 TURN 2 → 撤退 → Next。')
            + '進度與結果請看階段和日誌。', 'ok');
          await refreshState();
        } catch (err) {
          setMsg('one-cycle-msg', errText(err), 'err');
        } finally {
          app.pending.delete('one-cycle');
          renderButtons(app.state);
        }
      })();
    }
    const btnOneCycle = $('btn-one-cycle');
    if (btnOneCycle) btnOneCycle.addEventListener('click', () => submitOneCycle(false));
    const btnOneCycleLoop = $('btn-one-cycle-loop');
    if (btnOneCycleLoop) btnOneCycleLoop.addEventListener('click', () => submitOneCycle(true));

    if (btnSafe) btnSafe.addEventListener('click', () => {
      withPending('stop', async () => {
        setMsg('control-msg', '已送出安全停止，等這一輪做完就會收尾…', 'warn');
        await api('/api/stop', { method: 'POST', body: { mode: 'safe' } });
        await refreshState();
      });
    });

    if (btnNow) btnNow.addEventListener('click', () => {
      if (!window.confirm('立即停止會立刻中斷目前的等待（仍會走完整 shutdown）。確定要繼續嗎？')) return;
      withPending('stop-now', async () => {
        setMsg('control-msg', '已送出立即停止…', 'warn');
        await api('/api/stop', { method: 'POST', body: { mode: 'now' } });
        await refreshState();
      });
    });

    if (btnPause) btnPause.addEventListener('click', () => {
      const session = (app.state && app.state.session) || {};
      const next = !session.paused;
      withPending('pause', async () => {
        await api('/api/pause', { method: 'POST', body: { paused: next } });
        setMsg('control-msg', next ? '已暫停：下一輪迴圈起不再送出輸入。' : '已恢復執行。', next ? 'warn' : 'ok');
        await refreshState();
      });
    });

    if (btnTargets) btnTargets.addEventListener('click', () => {
      withPending('targets', async () => {
        setMsg('targets-msg', '查詢中…', '');
        const res = await api('/api/chrome/targets');
        if (!res || res.alive !== true) {
          setMsg('targets-msg', '沒有偵測到 debug Chrome（port：' + (res && res.port ? res.port : '無') + '）。', 'warn');
          return;
        }
        const targets = Array.isArray(res.targets) ? res.targets : [];
        const parts = targets.map((t, i) => {
          const title = (t && t.title) ? t.title : '（無標題）';
          const url = (t && t.url) ? t.url : '';
          return (i + 1) + '. ' + title + (url ? '　' + url : '');
        });
        setMsg('targets-msg',
          'debug Chrome port ' + res.port + '，共 ' + targets.length + ' 個分頁：' + (parts.length ? '　' + parts.join('　｜　') : '（沒有任何分頁）'),
          'ok');
      });
    });

    const btnShutdown = $('btn-shutdown');
    if (btnShutdown) btnShutdown.addEventListener('click', () => {
      if (!window.confirm('結束控制台會關閉這個伺服器（正在執行的流程會先立即停止）。確定要繼續嗎？')) return;
      withPending('shutdown', async () => {
        await api('/api/shutdown', { method: 'POST', body: {} });
        setMsg('control-msg', '控制台已關閉，可以關閉這個分頁了。', 'ok');
      });
    });
  }

  /* ------------------------------------------------------------------
     日誌頁
     ------------------------------------------------------------------ */
  const log = {
    lines: [],          // {seq, ts, date, level, text}
    seen: new Set(),    // 已收過的 seq（去重）
    maxSeq: 0,          // 最後收過的 seq（SSE 重連時當 since）
    autoScroll: true,
    q: '',
    level: 'all',
    trimmed: false,
    viewStale: true,    // DOM 與 lines 不同步，切回日誌頁時要整體重畫
    bufferInfo: null    // 後端回報的 levels / buffer_size / file 資訊
  };

  function logReset() {
    log.lines = [];
    log.seen = new Set();
    log.viewStale = true;
  }

  function levelOf(v) {
    const s = String(v || 'info').toLowerCase();
    return (s === 'warn' || s === 'error') ? s : 'info';
  }

  function logAppend(entry) {
    if (!entry || typeof entry !== 'object') return false;
    const seqNum = Number(entry.seq);
    const hasSeq = Number.isFinite(seqNum);
    if (hasSeq) {
      if (log.seen.has(seqNum)) return false;    // 用 seq 去重
      log.seen.add(seqNum);
      if (seqNum > log.maxSeq) log.maxSeq = seqNum;
    }
    log.lines.push({
      seq: hasSeq ? seqNum : null,
      ts: entry.ts !== undefined && entry.ts !== null ? String(entry.ts) : '',
      date: entry.date ? String(entry.date) : '',
      level: levelOf(entry.level),
      text: entry.text !== undefined && entry.text !== null ? String(entry.text) : ''
    });
    if (log.lines.length > MAX_LOG_LINES) {
      const drop = log.lines.splice(0, log.lines.length - MAX_LOG_LINES);
      for (const d of drop) if (d.seq !== null) log.seen.delete(d.seq);
      log.trimmed = true;
      // 注意：不要在這裡把 viewStale 設成 true，否則尾巴會停止更新；
      // DOM 的長度由 appendLogNodes 自己從最舊的開始丟。
    }
    return true;
  }

  function logMatches(rec) {
    if (log.level === 'info' && rec.level !== 'info') return false;
    // 與後端語意一致：warn 代表 warn + error
    if (log.level === 'warn' && rec.level !== 'warn' && rec.level !== 'error') return false;
    if (log.level === 'error' && rec.level !== 'error') return false;
    if (log.q && rec.text.toLowerCase().indexOf(log.q) < 0) return false;
    return true;
  }

  function logLineNode(rec) {
    const line = el('div', 'log-line lvl-' + rec.level);
    const ts = el('span', 'log-ts');
    // 日期另外包一層，窄螢幕時可以用 CSS 收起來，把寬度留給訊息
    if (rec.date) ts.appendChild(el('span', 'log-date', rec.date));
    ts.appendChild(el('span', 'log-time', (rec.date ? ' ' : '') + rec.ts));
    line.appendChild(ts);
    line.appendChild(el('span', 'log-lvl', rec.level.toUpperCase()));
    line.appendChild(el('span', 'log-text', rec.text));
    return line;
  }

  function appendLogNodes(records, scroll) {
    const view = $('log-view');
    if (!view) return;
    const frag = document.createDocumentFragment();
    let added = 0;
    for (const rec of records) {
      if (!logMatches(rec)) continue;
      frag.appendChild(logLineNode(rec));
      added += 1;
    }
    if (!added) return;
    view.appendChild(frag);
    while (view.childElementCount > MAX_LOG_LINES) view.removeChild(view.firstElementChild);
    if (scroll && log.autoScroll) view.scrollTop = view.scrollHeight;
  }

  function logFlushNew(record) {
    if (!record) return;
    if (app.activeTab !== 'log' || log.viewStale) return;   // 之後切回日誌頁會整體重畫
    appendLogNodes([record], true);
  }

  function renderLogAll() {
    const view = $('log-view');
    if (!view) return;
    clearNode(view);
    const start = Math.max(0, log.lines.length - MAX_LOG_LINES);
    const slice = log.lines.slice(start);
    appendLogNodes(slice, true);
    log.viewStale = false;
    updateLogStats();
  }

  function updateLogStats() {
    const node = $('log-stats');
    if (!node) return;
    const view = $('log-view');
    const shown = view ? view.childElementCount : 0;
    const parts = ['畫面 ' + shown + ' 行', '緩衝 ' + log.lines.length + ' 行'];
    const info = log.bufferInfo;
    if (info) {
      if (info.levels && typeof info.levels === 'object') {
        parts.push('級別：info ' + (info.levels.info || 0) + '／warn ' + (info.levels.warn || 0) + '／error ' + (info.levels.error || 0));
      }
      if (isNum(info.buffer_size)) parts.push('後端緩衝上限 ' + info.buffer_size);
    }
    if (log.trimmed) parts.push('（已超過 ' + MAX_LOG_LINES + ' 行，畫面只留最新的）');
    if (log.q) parts.push('過濾：「' + log.q + '」');
    parts.push('自動捲動：' + (log.autoScroll ? '開' : '關'));
    setText(node, parts.join('　｜　'));
  }

  async function logBackfill() {
    try {
      const d = await api('/api/log', { query: { limit: FETCH_LOG_LIMIT } });
      if (!d || typeof d !== 'object') return;
      if (d.reset) logReset();                       // 舊資料已被 ring buffer 丟掉 → 清空重畫
      const entries = Array.isArray(d.entries) ? d.entries : [];
      for (const e of entries) logAppend(e);
      if (isNum(d.next) && d.next > log.maxSeq) log.maxSeq = d.next;
      log.bufferInfo = {
        levels: d.levels || null,
        buffer_size: d.buffer_size,
        file: d.file
      };
      log.viewStale = true;
      if (app.activeTab === 'log') renderLogAll(); else updateLogStats();
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) {
        setText($('log-stats'), '讀取日誌失敗：' + errText(err));
      }
    }
  }

  function wireLog() {
    const qInput = $('log-q');
    const levelSel = $('log-level');
    const autoBox = $('log-autoscroll');
    const clearBtn = $('log-clear');
    const markBtn = $('log-mark');
    const fileBtn = $('log-file-search');
    const fileClose = $('log-file-close');
    const dl = $('log-download');

    if (dl) dl.href = '/api/log/download?t=' + encodeURIComponent(token || '');

    let timer = null;
    if (qInput) qInput.addEventListener('input', () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        log.q = qInput.value.trim().toLowerCase();
        log.viewStale = true;
        if (app.activeTab === 'log') renderLogAll();
      }, 180);
    });

    if (levelSel) levelSel.addEventListener('change', () => {
      log.level = levelSel.value;
      log.viewStale = true;
      if (app.activeTab === 'log') renderLogAll();
    });

    if (autoBox) autoBox.addEventListener('change', () => {
      log.autoScroll = autoBox.checked;
      if (log.autoScroll) {
        const view = $('log-view');
        if (view) view.scrollTop = view.scrollHeight;
      }
      updateLogStats();
    });

    if (clearBtn) clearBtn.addEventListener('click', () => {
      const view = $('log-view');
      clearNode(view);
      log.viewStale = false;       // 只清畫面；新的行照樣往下追加
      updateLogStats();
      toast('已清空日誌畫面（緩衝仍保留）', 'ok', 2600);
    });

    if (markBtn) markBtn.addEventListener('click', () => {
      withPending('mark', async () => {
        const text = window.prompt('要插入的標記文字（留空 = 使用預設）', '測試開始');
        if (text === null) return;                     // 使用者取消
        const body = text.trim() === '' ? {} : { text: text.trim() };
        const res = await api('/api/log/mark', { method: 'POST', body });
        toast('已插入標記（seq ' + (res && res.seq !== undefined ? res.seq : '?') + '）', 'ok', 2600);
      });
    });

    if (fileBtn) fileBtn.addEventListener('click', async () => {
      if (app.pending.has('logfile')) return;
      app.pending.add('logfile');
      const panel = $('log-file-panel');
      const info = $('log-file-info');
      const list = $('log-file-list');
      setText(info, '讀取 gbf_cdp.log 中…');
      if (panel) panel.hidden = false;
      try {
        const d = await api('/api/log/file', {
          query: {
            tail: 2000,
            q: log.q || undefined,
            level: log.level === 'all' ? undefined : log.level
          }
        });
        const entries = Array.isArray(d.entries) ? d.entries : [];
        clearNode(list);
        for (const e of entries) {
          list.appendChild(logLineNode({
            ts: e.ts !== undefined && e.ts !== null ? String(e.ts) : '',
            date: e.date ? String(e.date) : '',
            level: levelOf(e.level),
            text: e.text !== undefined && e.text !== null ? String(e.text) : ''
          }));
        }
        const bits = [
          '符合 ' + entries.length + ' 行',
          '檔案共 ' + (isNum(d.total_lines) ? d.total_lines : '?') + ' 行'
        ];
        if (d.truncated) bits.push('（只取了最後 2000 行，較舊的部分未納入）');
        if (log.q) bits.push('搜尋：「' + log.q + '」');
        if (log.level !== 'all') bits.push('級別：' + log.level);
        setText(info, bits.join('　｜　'));
      } catch (err) {
        setText(info, '讀取失敗：' + errText(err));
        clearNode(list);
      } finally {
        app.pending.delete('logfile');
      }
    });

    if (fileClose) fileClose.addEventListener('click', () => {
      const panel = $('log-file-panel');
      if (panel) panel.hidden = true;
    });
  }

  /* ------------------------------------------------------------------
     設定頁（schema 驅動表單）
     ------------------------------------------------------------------ */
  const cfg = {
    loaded: false,
    loading: false,
    schema: [],
    values: {},
    defaults: {},
    rev: null,
    path: '',
    exists: false,
    fields: new Map()
  };

  function localNumCheck(spec, raw) {
    const s = String(raw === undefined || raw === null ? '' : raw).trim();
    if (s === '') return { error: '不可留空' };
    const n = Number(s);
    if (!Number.isFinite(n)) return { error: '必須是數字' };
    if (spec.type === 'int' && !Number.isInteger(n)) return { error: '必須是整數' };
    if (isNum(spec.min) && n < spec.min) return { error: '不可小於 ' + spec.min };
    if (isNum(spec.max) && n > spec.max) return { error: '不可大於 ' + spec.max };
    return { value: n };
  }

  function numberInput(spec, value) {
    const inp = el('input');
    inp.type = 'number';
    if (isNum(spec.min)) inp.min = String(spec.min);
    if (isNum(spec.max)) inp.max = String(spec.max);
    if (isNum(spec.step)) inp.step = String(spec.step);
    else inp.step = spec.type === 'int' ? '1' : 'any';
    if (isNum(value)) inp.value = String(value);
    else if (value !== undefined && value !== null && value !== '') inp.value = String(value);
    return inp;
  }

  // 建立單一欄位；回傳 {node, get, set, setError}
  function buildField(spec) {
    const box = el('div', 'field');
    box.dataset.key = spec.key;
    const errEl = el('p', 'field-error');
    const type = spec.type || 'str';
    let labelText = spec.label || spec.key;
    if (spec.unit) labelText += '（' + spec.unit + '）';
    let get = null, set = null;

    if (type === 'bool') {
      const cb = el('input');
      cb.type = 'checkbox';
      cb.checked = !!specValue(spec);
      const lab = el('label', 'check');
      lab.appendChild(cb);
      lab.appendChild(el('span', null, labelText));
      box.appendChild(lab);
      get = () => ({ value: cb.checked });
      set = (v) => { cb.checked = !!v; };
    } else if (type === 'int' || type === 'float') {
      const lab = el('label', null, labelText);
      const inp = numberInput(spec, specValue(spec));
      lab.setAttribute('for', 'f-' + spec.key);
      inp.id = 'f-' + spec.key;
      box.appendChild(lab);
      box.appendChild(inp);
      get = () => localNumCheck(spec, inp.value);
      set = (v) => { inp.value = (v === null || v === undefined) ? '' : String(v); };
    } else if (type === 'str_list') {
      const lab = el('label', null, labelText + '（一行一個）');
      const ta = el('textarea');
      ta.rows = 4;
      let comma = false;
      const list = Array.isArray(specValue(spec)) ? specValue(spec) : [];
      ta.value = list.map((x) => String(x)).join('\n');
      const toggle = el('input');
      toggle.type = 'checkbox';
      const tlab = el('label', 'check inline');
      tlab.appendChild(toggle);
      tlab.appendChild(el('span', null, '以逗號分隔'));
      toggle.addEventListener('change', () => {
        const items = comma
          ? ta.value.split(/\r?\n/).map((s) => s.trim()).filter((s) => s !== '')
          : ta.value.split(',').map((s) => s.trim()).filter((s) => s !== '');
        comma = toggle.checked;
        ta.value = comma ? items.join(', ') : items.join('\n');
      });
      box.appendChild(lab);
      box.appendChild(ta);
      box.appendChild(tlab);
      const read = () => {
        const raw = comma ? ta.value.split(',') : ta.value.split(/\r?\n/);
        return raw.map((s) => s.trim()).filter((s) => s !== '');
      };
      get = () => ({ value: read() });
      set = (v) => {
        const arr = Array.isArray(v) ? v.map((x) => String(x))
          : (v === null || v === undefined || v === '' ? [] : [String(v)]);
        ta.value = comma ? arr.join(', ') : arr.join('\n');
      };
    } else if (type === 'point' || type === 'rect' || type === 'range') {
      const cols = type === 'point' ? ['x', 'y'] : (type === 'rect' ? ['x', 'y', '寬', '高'] : ['最小', '最大']);
      const lab = el('label', null, labelText);
      const wrap = el('div', 'multi');
      const inputs = [];
      const arr = Array.isArray(specValue(spec)) ? specValue(spec) : [];
      for (let i = 0; i < cols.length; i++) {
        const inp = numberInput(spec, arr[i]);
        inp.title = cols[i];
        inp.setAttribute('aria-label', labelText + ' ' + cols[i]);
        inputs.push(inp);
        wrap.appendChild(inp);
      }
      const hint = el('span', 'multi-label', cols.join('／'));
      box.appendChild(lab);
      box.appendChild(wrap);
      box.appendChild(hint);
      get = () => {
        const out = [];
        for (let i = 0; i < inputs.length; i++) {
          const r = localNumCheck(spec, inputs[i].value);
          if (r.error) return { error: cols[i] + '：' + r.error };
          out.push(r.value);
        }
        return { value: out };
      };
      set = (v) => {
        const arr2 = Array.isArray(v) ? v : [];
        for (let i = 0; i < inputs.length; i++) {
          inputs[i].value = (arr2[i] === undefined || arr2[i] === null) ? '' : String(arr2[i]);
        }
      };
    } else if (type === 'pairs_int') {
      const lab = el('label', null, labelText + '（每列兩個數字）');
      const wrap = el('div', 'pairs');
      let counter = 0;
      const addRow = (pair) => {
        counter += 1;
        const row = el('div', 'pair-row');
        row.appendChild(el('span', 'pair-x', '#' + counter));
        const a = numberInput(spec, pair ? pair[0] : null);
        const b = numberInput(spec, pair ? pair[1] : null);
        a.setAttribute('aria-label', labelText + ' 第 ' + counter + ' 列第一欄');
        b.setAttribute('aria-label', labelText + ' 第 ' + counter + ' 列第二欄');
        const del = el('button', 'btn ghost small', '刪除');
        del.type = 'button';
        del.addEventListener('click', () => {
          row.remove();
          if (!wrap.childElementCount) addRow(null);
        });
        row.appendChild(a);
        row.appendChild(el('span', 'pair-x', '／'));
        row.appendChild(b);
        row.appendChild(del);
        wrap.appendChild(row);
      };
      const arr = Array.isArray(specValue(spec)) ? specValue(spec) : [];
      for (const p of arr) addRow(Array.isArray(p) ? p : []);
      if (!arr.length) addRow(null);
      const addBtn = el('button', 'btn ghost small', '新增一列');
      addBtn.type = 'button';
      addBtn.addEventListener('click', () => addRow(null));
      box.appendChild(lab);
      box.appendChild(wrap);
      box.appendChild(addBtn);
      get = () => {
        const out = [];
        const rows = Array.from(wrap.querySelectorAll('.pair-row'));
        for (let i = 0; i < rows.length; i++) {
          const ins = rows[i].querySelectorAll('input');
          const ra = localNumCheck(spec, ins[0] ? ins[0].value : '');
          if (ra.error) return { error: '第 ' + (i + 1) + ' 列第一欄：' + ra.error };
          const rb = localNumCheck(spec, ins[1] ? ins[1].value : '');
          if (rb.error) return { error: '第 ' + (i + 1) + ' 列第二欄：' + rb.error };
          out.push([ra.value, rb.value]);
        }
        return { value: out };
      };
      set = (v) => {
        clearNode(wrap);
        counter = 0;
        const arr2 = Array.isArray(v) ? v : [];
        for (const p of arr2) addRow(Array.isArray(p) ? p : []);
        if (!arr2.length) addRow(null);
      };
    } else {
      // str（預設）
      const lab = el('label', null, labelText);
      const inp = el('input');
      inp.type = 'text';
      inp.id = 'f-' + spec.key;
      lab.setAttribute('for', inp.id);
      const v = specValue(spec);
      inp.value = (v === null || v === undefined) ? '' : String(v);
      box.appendChild(lab);
      box.appendChild(inp);
      get = () => ({ value: inp.value });
      set = (val) => { inp.value = (val === null || val === undefined) ? '' : String(val); };
    }

    if (spec.help) box.appendChild(el('p', 'help', spec.help));
    box.appendChild(errEl);

    const api2 = {
      spec,
      get,
      set,
      setError(msg) {
        setText(errEl, msg || '');
        box.classList.toggle('bad', !!msg);
      },
      clearError() { setText(errEl, ''); box.classList.remove('bad'); }
    };
    return { node: box, api: api2 };
  }

  function specValue(spec) {
    if (spec.key in cfg.values) return cfg.values[spec.key];
    if (spec.key in cfg.defaults) return cfg.defaults[spec.key];
    return spec.default;
  }

  function renderConfigForm() {
    const host = $('cfg-form');
    if (!host) return;
    clearNode(host);
    cfg.fields.clear();

    if (!cfg.schema.length) {
      host.appendChild(el('div', 'card', '後端沒有回傳任何 schema 欄位。'));
      return;
    }

    // schema 已由後端依 group 排序；這裡保留 group 第一次出現的順序
    const groups = new Map();
    for (const spec of cfg.schema) {
      if (!spec || !spec.key) continue;
      const g = spec.group || '其他';
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(spec);
    }

    for (const [gname, specs] of groups) {
      const card = el('section', 'card');
      card.appendChild(el('h2', null, gname));
      const basic = el('div', 'fields');
      let advBox = null, advFields = null;
      for (const spec of specs) {
        const built = buildField(spec);
        cfg.fields.set(spec.key, built.api);
        if (spec.advanced) {
          if (!advBox) {
            advBox = el('details', 'adv');
            advBox.appendChild(el('summary', null, '進階'));
            advFields = el('div', 'fields');
            advBox.appendChild(advFields);
          }
          advFields.appendChild(built.node);
        } else {
          basic.appendChild(built.node);
        }
      }
      card.appendChild(basic);
      if (advBox) card.appendChild(advBox);
      host.appendChild(card);
    }
  }

  function collectConfig(applyTo) {
    const out = {};
    const errs = [];
    for (const [key, f] of cfg.fields) {
      const r = f.get();
      if (r.error) {
        if (applyTo) f.setError(r.error);
        errs.push((f.spec.label || key) + '：' + r.error);
      } else {
        if (applyTo) f.clearError();
        out[key] = r.value;
      }
    }
    return { values: out, errors: errs };
  }

  function cfgMsg(text, kind) {
    setMsg('cfg-msg', text, kind);
  }

  function updateCfgStatus() {
    const node = $('cfg-status');
    if (!node) return;
    if (!cfg.loaded) { setText(node, '尚未載入設定。'); return; }
    const bits = [];
    bits.push('欄位 ' + cfg.fields.size + ' 個');
    if (cfg.rev !== null && cfg.rev !== undefined) bits.push('rev ' + cfg.rev);
    if (cfg.path) bits.push(cfg.path);
    bits.push(cfg.exists ? 'config.json 已存在' : 'config.json 不存在（使用預設值）');
    const sc = app.state && app.state.config;
    if (sc && sc.dirty === true) bits.push('有未寫入的變更（dirty）');
    setText(node, bits.join('　｜　'));
  }

  function renderConfigStatus(state) {
    if (!cfg.loaded) return;
    const sc = state.config;
    if (sc && isNum(sc.rev)) cfg.rev = sc.rev;
    updateCfgStatus();
  }

  async function cfgLoad() {
    if (cfg.loading) return;
    cfg.loading = true;
    cfgMsg('載入設定中…', '');
    try {
      const d = await api('/api/config');
      cfg.schema = Array.isArray(d.schema) ? d.schema : [];
      cfg.values = (d.values && typeof d.values === 'object') ? d.values : {};
      cfg.defaults = (d.defaults && typeof d.defaults === 'object') ? d.defaults : {};
      cfg.rev = d.rev === undefined ? null : d.rev;
      cfg.path = d.path ? String(d.path) : '';
      cfg.exists = !!d.exists;
      cfg.loaded = true;
      renderConfigForm();
      updateCfgStatus();
      cfgMsg('已載入 ' + cfg.schema.length + ' 個設定欄位。', 'ok');
    } catch (err) {
      cfgMsg('讀取設定失敗：' + errText(err), 'err');
    } finally {
      cfg.loading = false;
    }
  }

  async function cfgSave() {
    if (app.pending.has('cfg-save')) return;
    const collected = collectConfig(true);
    if (collected.errors.length) {
      cfgMsg('有 ' + collected.errors.length + ' 個欄位需要修正：' + collected.errors.join('；'), 'err');
      return;
    }
    app.pending.add('cfg-save');
    cfgMsg('儲存中…', '');
    try {
      const d = await api('/api/config', { method: 'POST', body: { values: collected.values } });
      if (d && isNum(d.rev)) cfg.rev = d.rev;
      const warns = Array.isArray(d && d.warnings) ? d.warnings : [];
      cfgMsg('已儲存（rev ' + (d && d.rev !== undefined ? d.rev : '?') + '，套用方式：' + ((d && d.applied) || '未知') + '）'
        + (warns.length ? '；提醒：' + warns.join('；') : ''), warns.length ? 'warn' : 'ok');
      updateCfgStatus();
      try { await refreshState(); } catch (e) { /* 狀態稍後由 SSE 補上 */ }
    } catch (err) {
      const fields = (err instanceof ApiError && err.payload && err.payload.fields) ? err.payload.fields : null;
      if (fields) {
        let marked = 0;
        for (const key of Object.keys(fields)) {
          const f = cfg.fields.get(key);
          if (f) { f.setError(String(fields[key])); marked += 1; }
        }
        cfgMsg('後端拒絕了 ' + Object.keys(fields).length + ' 個欄位'
          + (marked ? '（已標在對應欄位旁）' : '（欄位不在這份 schema 內）') + '：' + errText(err), 'err');
      } else {
        cfgMsg('儲存失敗：' + errText(err), 'err');
      }
    } finally {
      app.pending.delete('cfg-save');
    }
  }

  async function cfgReset() {
    if (!window.confirm('確定要還原所有設定為預設值嗎？（會覆寫 config.json）')) return;
    if (!window.confirm('再次確認：這會把 config.json 的所有欄位寫回預設值，無法復原。要繼續嗎？')) return;
    cfgMsg('還原中…', '');
    try {
      await api('/api/config/reset', { method: 'POST', body: { all: true } });
      cfgMsg('已還原為預設值。', 'ok');
      await cfgLoad();
      toast('設定已還原為預設值', 'ok');
    } catch (err) {
      cfgMsg('還原失敗：' + errText(err), 'err');
    }
  }

  function cfgExport() {
    const collected = collectConfig(true);
    if (collected.errors.length) {
      cfgMsg('有 ' + collected.errors.length + ' 個欄位需要修正，先修正再匯出：' + collected.errors.join('；'), 'err');
      return;
    }
    const stamp = (() => {
      const d = new Date();
      return d.getFullYear() + pad2(d.getMonth() + 1) + pad2(d.getDate()) + '-' + pad2(d.getHours()) + pad2(d.getMinutes());
    })();
    const blob = new Blob([JSON.stringify(collected.values, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = el('a');
    a.href = url;
    a.download = 'gbf-config-' + stamp + '.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
    cfgMsg('已匯出 ' + Object.keys(collected.values).length + ' 個欄位（' + a.download + '）。', 'ok');
  }

  function cfgImport(file) {
    const reader = new FileReader();
    reader.onerror = () => cfgMsg('讀取檔案失敗。', 'err');
    reader.onload = () => {
      let obj = null;
      try {
        obj = JSON.parse(String(reader.result));
      } catch (e) {
        cfgMsg('匯入失敗：不是合法的 JSON（' + e.message + '）。', 'err');
        return;
      }
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
        cfgMsg('匯入失敗：JSON 最外層必須是物件。', 'err');
        return;
      }
      const values = (obj.values && typeof obj.values === 'object') ? obj.values : obj;
      let applied = 0;
      const unknown = [];
      for (const key of Object.keys(values)) {
        const f = cfg.fields.get(key);
        if (!f) { unknown.push(key); continue; }
        try { f.set(values[key]); f.clearError(); applied += 1; } catch (e) { /* 單一欄位失敗不影響其他 */ }
      }
      cfgMsg('已匯入 ' + applied + ' 個欄位'
        + (unknown.length ? '；忽略 ' + unknown.length + ' 個不在此 schema 的鍵：' + unknown.join('、') : '')
        + '。確認內容後請按「儲存」寫入 config.json。', unknown.length ? 'warn' : 'ok');
    };
    reader.readAsText(file, 'utf-8');
  }

  function wireConfig() {
    const save = $('cfg-save');
    const reset = $('cfg-reset');
    const exp = $('cfg-export');
    const imp = $('cfg-file');
    const reload = $('cfg-reload');

    if (save) save.addEventListener('click', cfgSave);
    if (reset) reset.addEventListener('click', cfgReset);
    if (exp) exp.addEventListener('click', cfgExport);
    if (reload) reload.addEventListener('click', () => cfgLoad());
    if (imp) imp.addEventListener('change', () => {
      const file = imp.files && imp.files[0];
      if (file) cfgImport(file);
      imp.value = '';   // 允許重複匯入同一個檔名
    });
  }

  /* ------------------------------------------------------------------
     分頁切換
     ------------------------------------------------------------------ */
  function selectTab(name, updateHash) {
    if (TABS.indexOf(name) < 0) name = 'control';
    app.activeTab = name;
    for (const t of document.querySelectorAll('.tab')) {
      t.setAttribute('aria-selected', String(t.dataset.tab === name));
    }
    for (const p of document.querySelectorAll('.panel')) {
      p.hidden = (p.id !== 'panel-' + name);
    }
    if (updateHash) {
      try {
        if (('#' + name) !== location.hash) location.hash = name;
      } catch (e) { /* 忽略 */ }
    }
    if (name === 'log') {
      if (log.viewStale) renderLogAll(); else updateLogStats();
    }
    if (name === 'config' && !cfg.loaded && !cfg.loading) cfgLoad();
  }

  function setupTabs() {
    for (const t of document.querySelectorAll('.tab')) {
      t.addEventListener('click', () => selectTab(t.dataset.tab, true));
    }
    window.addEventListener('hashchange', () => {
      selectTab((location.hash || '').replace(/^#/, ''), false);
    });
    const initial = (location.hash || '').replace(/^#/, '');
    selectTab(TABS.indexOf(initial) >= 0 ? initial : 'control', false);
  }

  /* ------------------------------------------------------------------
     啟動
     ------------------------------------------------------------------ */
  async function bootstrap() {
    renderGate();
    setupTabs();
    wireStartOptionPersistence();
    wireControl();
    wireLog();
    wireConfig();
    renderButtons(null);
    updateCfgStatus();

    if (tokenState !== 'ok') {
      // 沒有 token 就不會連線：連線燈直接顯示異常，不要一直停在「連線中…」
      connSet('bad', tokenState === 'bad' ? 'token 被拒絕' : '缺少 token');
      setMsg('control-msg', GATE_TEXT[tokenState], 'err');
      return;
    }

    try {
      await refreshState();
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 401)) {
        setMsg('control-msg', '讀取初始狀態失敗：' + errText(err), 'err');
      }
      if (tokenState !== 'ok') return;
    }

    await logBackfill();
    if (app.activeTab === 'log') renderLogAll();
    connectSSE();

    // 每秒更新倒數／時間（純本地時鐘換算，不改變狀態來源）
    setInterval(tick, 1000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootstrap);
  } else {
    bootstrap();
  }
})();
