# -*- coding: utf-8 -*-
"""GBF 控制台 —— 本機 Web UI 伺服器（只用 Python 標準庫，零新增 pip 套件）。

用法::

    python gbf_webui.py                 # 開 http://127.0.0.1:8760/
    python gbf_webui.py --port 9000 --no-browser
    python gbf_webui.py --config D:\\gbf-config.json

設計重點：

- **只綁 127.0.0.1**，而且每次啟動一組隨機 token；`/api/*` 全部要帶 token
  （標頭 `X-GBF-Token` 或查詢字串 `?t=`）。另外檢查 `Host` 標頭與 POST 的
  `Origin`，擋掉 DNS rebinding 與其他網頁的跨站請求。
- 後端**不新增任何 pip 套件**：`http.server` 做請求、SSE 做即時推送。
- 真正在跑的是 `gbf_cdp.run_session()`（與命令列版同一條路徑），
  它跑在自己的執行緒；停止／暫停是透過 `gbf_runtime` 的旗標合作完成，
  不是把執行緒砍掉。

API 契約見 `webui/API.md`。
"""

import argparse
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import gbf_cdp
    import gbf_config
    import gbf_runtime
    from gbf_runtime import RT
except ImportError as exc:
    # 最常見的是：這台機器的 python 沒有裝 numpy／Pillow。給中文說明，
    # 而不是丟一段 traceback 給第一次用的人看。
    if 'numpy' in str(exc) or 'PIL' in str(exc):
        sys.stderr.write(
            '\n這個 Python 缺少 numpy／Pillow，控制台需要它們才能讀取畫面。\n'
            '請先安裝：\n\n    %s -m pip install Pillow numpy\n\n'
            '（或者直接用 GBF控制台.bat —— 它會自己挑一個真的裝好的 Python）\n\n'
            % (sys.executable or 'python'))
        raise SystemExit(1)
    raise

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, 'webui')
VERSION = '1.0'
MAX_BODY = 1024 * 1024          # 1 MB 上限
MAX_LOG_LINES = 20000
STATIC_EXT = ('.html', '.js', '.css', '.svg', '.png', '.ico', '.json',
              '.woff2', '.map', '.txt')
DEFAULT_PORT = 8760


# ===================== 背景執行（一條 session = 一個執行緒）=====================
class SessionManager(object):
    """管理「自動刷本」的執行緒；同時確保一次只有一條在跑。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._thread = None

    @property
    def running(self):
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self, options):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False, '已經在執行中'
            opts = gbf_cdp.session_options(options)
            self._thread = threading.Thread(target=self._run, args=(opts,),
                                            name='gbf-session', daemon=True)
            self._thread.start()
        return True, None

    def _run(self, opts):
        try:
            gbf_cdp.run_session(opts)
        except BaseException as e:                  # noqa: BLE001 - 執行緒不能死得無聲無息
            RT.emit('！背景執行緒未預期結束：%r' % (e,), level='error')
            try:
                RT.session_finish('未預期例外：%r' % (e,), phase='error')
            except Exception:
                pass

    def stop(self, mode='safe'):
        if not self.running:
            return False, '目前沒有在執行'
        RT.request_stop(mode)
        return True, mode

    def pause(self, paused):
        if not self.running:
            return False, '目前沒有在執行'
        RT.set_paused(bool(paused))
        return True, bool(paused)

    def wait(self, timeout=None):
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return not self.running


SESSIONS = SessionManager()

# SSE 連線數上限：每一個連線都占一個執行緒，不擋的話光是重連風暴就能把
# 執行緒吃光（超過就回 503，瀏覽器自己會退避重試）。
MAX_SSE = 16
SSE_LOCK = threading.Lock()
SSE_CLIENTS = [0]


def _sse_acquire():
    with SSE_LOCK:
        if SSE_CLIENTS[0] >= MAX_SSE:
            return False
        SSE_CLIENTS[0] += 1
        return True


def _sse_release():
    with SSE_LOCK:
        SSE_CLIENTS[0] = max(0, SSE_CLIENTS[0] - 1)


# ===================== 工具 =====================
def _read_lines(path, tail=2000):
    """讀檔案最後 tail 行（用 deque 限長，不會把整個大檔吃進記憶體）。"""
    lines = deque(maxlen=max(1, min(int(tail or 2000), MAX_LOG_LINES)))
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            lines.append(line.rstrip('\n'))
    return list(lines)


def _parse_log_line(line, seq):
    """把 `HH:MM:SS 訊息` 拆成 entry（沒有時間戳的就整行當訊息）。"""
    m = re.match(r'^(\d{2}:\d{2}:\d{2}) (.*)$', line)
    ts, text = (m.group(1), m.group(2)) if m else ('', line)
    return {'seq': seq, 'ts': ts, 'date': '', 'level': gbf_runtime._infer_level(text),
            'text': text}


def _log_file_rows(tail=2000):
    info = RT.log_file_info()
    path = info.get('file') or gbf_cdp.LOG_FILE
    if not path or not os.path.exists(path):
        return [], 0
    lines = _read_lines(path, tail)
    entries = [_parse_log_line(line, i + 1) for i, line in enumerate(lines)]
    return entries, info.get('file_lines') or len(lines)


def json_values(cfg=None):
    """目前設定（JSON 友善形狀）。"""
    merged, _errors = gbf_config.validate({}, base=cfg if cfg is not None else gbf_cdp.CFG)
    return merged


def default_values():
    return {key: gbf_config._jsonable(value) for key, value in gbf_config.DEFAULTS.items()}


# ===================== HTTP handler =====================
class Handler(BaseHTTPRequestHandler):
    server_version = 'GBFConsole/' + VERSION
    sys_version = ''

    # ---- 基本輸出 ----
    def log_message(self, fmt, *args):
        if getattr(self.server, 'verbose', False):
            message = fmt % args
            # The startup token can be supplied as ?t= for EventSource. Never
            # write that credential to verbose request logs.
            message = re.sub(r'([?&]t=)[^&\s]+', r'\1<redacted>', message)
            sys.stderr.write('%s - %s\n' % (self.address_string(), message))

    def _send(self, status, body, ctype, extra=None, head_only=False):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self._send(status, body, 'application/json; charset=utf-8')

    def _error(self, status, message, extra=None):
        payload = {'ok': False, 'error': message}
        if extra:
            payload.update(extra)
        self._json(payload, status)

    # ---- 安全性檢查 ----
    def _host_ok(self):
        host = (self.headers.get('Host') or '').strip().lower()
        port = self.server.server_address[1]
        return host in ('127.0.0.1:%d' % port, 'localhost:%d' % port, '[::1]:%d' % port)

    def _token_ok(self):
        token = self.server.token
        given = self.headers.get('X-GBF-Token')
        if not given:
            query = self._query()
            given = (query.get('t') or [None])[0]
        return bool(given) and secrets.compare_digest(str(given), token)

    def _origin_ok(self):
        origin = self.headers.get('Origin')
        if not origin:
            return False
        port = self.server.server_address[1]
        return origin in ('http://127.0.0.1:%d' % port, 'http://localhost:%d' % port)

    # ---- 請求解析 ----
    def _query(self):
        from urllib.parse import parse_qs
        path = self.path.split('?', 1)
        return parse_qs(path[1] if len(path) > 1 else '')

    def _path(self):
        return self.path.split('?', 1)[0]

    def _body(self):
        if self.headers.get('Transfer-Encoding'):
            raise ValueError('不接受 Transfer-Encoding 請求')
        lengths = self.headers.get_all('Content-Length') or []
        if len(lengths) != 1:
            raise ValueError('需要唯一的 Content-Length 標頭')
        try:
            length = int(lengths[0])
        except (TypeError, ValueError):
            raise ValueError('Content-Length 格式不正確')
        if length < 0:
            raise ValueError('Content-Length 不可為負數')
        if length == 0:
            return {}
        if length > MAX_BODY:
            raise ValueError('請求內容過大')
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError('請求內容未完整送達')
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode('utf-8', 'replace'))
        except ValueError:
            raise ValueError('請求內容不是合法 JSON')
        if not isinstance(data, dict):
            raise ValueError('請求內容必須是 JSON 物件')
        return data

    def _int_arg(self, query, key, default, low, high):
        try:
            value = int((query.get(key) or [default])[0])
        except (TypeError, ValueError):
            value = default
        return max(low, min(value, high))

    def _str_arg(self, query, key):
        value = (query.get(key) or [''])[0]
        return value.strip()

    # ---- 路由 ----
    def do_GET(self):
        self._dispatch('GET')

    def do_HEAD(self):
        self._dispatch('HEAD')

    def do_POST(self):
        self._dispatch('POST')

    def _dispatch(self, method):
        try:
            if not self._host_ok():
                self._error(403, 'Host 標頭不對（只接受本機）')
                return
            path = self._path()

            if method in ('GET', 'HEAD') and path in ('/', '/index.html'):
                self._serve_index(head_only=(method == 'HEAD'))
                return
            if method in ('GET', 'HEAD') and path == '/favicon.ico':
                self._send(204, b'', 'image/x-icon', head_only=(method == 'HEAD'))
                return
            if method in ('GET', 'HEAD') and path.startswith('/static/'):
                self._serve_static(path[len('/static/'):], head_only=(method == 'HEAD'))
                return

            if not path.startswith('/api/'):
                self._error(404, '沒有這個路徑：%s' % path)
                return
            if not self._token_ok():
                self._error(401, 'bad token（請用啟動時印出的完整網址開啟）')
                return
            if method == 'POST' and not self._origin_ok():
                self._error(403, 'Origin 不同源')
                return

            handler = _ROUTES.get((method, path)) or _ROUTES.get(('*', path))
            if handler is None:
                self._error(404, '沒有這個 API：%s' % path)
                return
            handler(self)
        except ValueError as e:
            self._error(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:                            # noqa: BLE001 - 任何錯誤都要回一個 JSON
            try:
                self._error(500, '伺服器內部錯誤（詳情請查看本機日誌）')
            except Exception:
                pass
            RT.emit('！HTTP API 未預期錯誤：%s' % type(e).__name__, level='error')
            if getattr(self.server, 'verbose', False):
                import traceback
                traceback.print_exc()

    # ---- 靜態檔案 ----
    def _serve_index(self, head_only=False):
        self._serve_file(os.path.join(WEB_DIR, 'index.html'), head_only=head_only)

    def _serve_static(self, name, head_only=False):
        name = name.split('?', 1)[0]
        if not name or name.startswith('.') or '/' in name or '\\' in name:
            self._error(404, '沒有這個檔案')
            return
        if os.path.splitext(name)[1].lower() not in STATIC_EXT:
            self._error(404, '沒有這個檔案')
            return
        self._serve_file(os.path.join(WEB_DIR, name), head_only=head_only)

    def _serve_file(self, path, head_only=False):
        real = os.path.realpath(path)
        try:
            contained = os.path.commonpath((os.path.realpath(WEB_DIR), real)) == os.path.realpath(WEB_DIR)
        except ValueError:
            contained = False
        if not contained or not os.path.isfile(real):
            self._error(404, '前端檔案不存在（webui/ 是不是還沒建立？）')
            return
        with open(real, 'rb') as f:
            body = f.read()
        ctype = {
            '.html': 'text/html; charset=utf-8',
            '.js': 'application/javascript; charset=utf-8',
            '.css': 'text/css; charset=utf-8',
            '.svg': 'image/svg+xml',
            '.png': 'image/png',
            '.json': 'application/json; charset=utf-8',
            '.txt': 'text/plain; charset=utf-8',
        }.get(os.path.splitext(real)[1].lower(), 'application/octet-stream')
        self._send(200, body, ctype, head_only=head_only)

    # ---- /api/state ----
    def api_state(self):
        snap = RT.snapshot()
        info = gbf_cdp.session_options(RT.options)
        snap['options'] = {k: snap['options'].get(k, v) for k, v in info.items()}
        snap['server']['url'] = 'http://127.0.0.1:%d/' % self.server.server_address[1]
        snap['session']['running'] = bool(snap['session']['running'] and SESSIONS.running)
        self._json(snap)

    # ---- /api/events（SSE）----
    def api_events(self):
        since = self._int_arg(self._query(), 'since', 0, 0, 2 ** 31)
        if not _sse_acquire():
            self._error(503, '同時連線的即時串流太多（上限 %d），請稍後再試' % MAX_SSE)
            return
        try:
            self._stream_events(since)
        finally:
            _sse_release()

    def _stream_events(self, since):
        # 送資料的逾時上限：正常情況每秒都會寫成功；只有對端已經消失、而 kernel
        # 的傳送緩衝又還沒滿時才會卡住。逾時會拋 TimeoutError（OSError 的子類），
        # 讓我們照樣把連線數的額度還回去，不會留下永遠不死的執行緒。
        try:
            self.connection.settimeout(60)
        except Exception:
            pass
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        last_seq = since
        last_ping = time.time()
        try:
            self._sse('state', RT.snapshot())
            while True:
                entries, _reset = RT.wait_log(last_seq, timeout=1.0)
                for entry in entries:
                    self._sse('log', entry)
                if entries:
                    last_seq = entries[-1]['seq']
                self._sse('state', RT.snapshot())
                now = time.time()
                if now - last_ping >= 15.0:
                    last_ping = now
                    self._sse('ping', {'now': now})
                else:
                    # 註解行：中間的 proxy／防火牆看到有資料就不會把連線切掉
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _sse(self, event, data):
        payload = 'event: %s\ndata: %s\n\n' % (
            event, json.dumps(data, ensure_ascii=False))
        self.wfile.write(payload.encode('utf-8'))
        self.wfile.flush()

    # ---- /api/log ----
    def api_log(self):
        query = self._query()
        since = self._int_arg(query, 'since', 0, 0, 2 ** 31)
        limit = self._int_arg(query, 'limit', 500, 1, 2000)
        data = RT.log_entries(since=since, limit=limit)
        entries = RT.filter_entries(data['entries'], self._str_arg(query, 'q'),
                                    self._str_arg(query, 'level'))
        self._json({'ok': True, 'entries': entries, 'next': data['next'],
                    'reset': data['reset'], 'truncated': data['truncated'],
                    'levels': data['levels'], 'buffer_size': data['buffer_size']})

    def api_log_file(self):
        query = self._query()
        tail = self._int_arg(query, 'tail', 2000, 1, MAX_LOG_LINES)
        entries, total = _log_file_rows(tail)
        entries = RT.filter_entries(entries, self._str_arg(query, 'q'),
                                    self._str_arg(query, 'level'))
        levels = {'info': 0, 'warn': 0, 'error': 0}
        for entry in entries:
            levels[entry['level']] = levels.get(entry['level'], 0) + 1
        self._json({'ok': True, 'entries': entries, 'total_lines': total,
                    'truncated': total > len(entries), 'levels': levels,
                    'source': 'file'})

    def api_log_download(self):
        path = RT.log_file_info().get('file') or gbf_cdp.LOG_FILE
        if not path or not os.path.exists(path):
            self._error(404, '還沒有日誌檔')
            return
        with open(path, 'rb') as f:
            body = f.read()
        self._send(200, body, 'text/plain; charset=utf-8',
                   extra={'Content-Disposition': 'attachment; filename="gbf_cdp.log"'})

    def api_log_mark(self):
        body = self._body()
        text = str(body.get('text') or '').strip() or '—— 手動標記 ——'
        entry = RT.emit('— ' + text + ' —', level='info')
        self._json({'ok': True, 'seq': entry['seq']})

    # ---- /api/config ----
    def api_config_get(self):
        values = json_values()
        self._json({
            'ok': True,
            'path': gbf_config.config_path(),
            'exists': os.path.exists(gbf_config.config_path()),
            'rev': RT.config_rev,
            'values': values,
            'defaults': default_values(),
            'schema': gbf_config.SCHEMA,
            'changed': gbf_config.diff_from_default(values),
        })

    def api_config_set(self):
        body = self._body()
        values = body.get('values')
        if not isinstance(values, dict) or not values:
            self._error(400, '需要 values 物件')
            return
        merged, errors, rev = gbf_cdp.apply_config(
            values, save=True, path=gbf_config.config_path())
        if errors:
            self._error(400, '設定驗證失敗', extra={'fields': errors})
            return
        RT.emit('控制台：已套用 %d 項設定並寫入 %s'
                % (len(values), gbf_config.config_path()))
        self._json({'ok': True, 'rev': rev, 'applied': 'live',
                    'values': json_values(), 'warnings': []})

    def api_config_reset(self):
        body = self._body()
        if body.get('all'):
            keys = list(gbf_config.DEFAULTS.keys())
        else:
            keys = [k for k in (body.get('keys') or []) if k in gbf_config.DEFAULTS]
        if not keys:
            self._error(400, '需要 all=true 或 keys 清單')
            return
        values = {key: gbf_config._jsonable(gbf_config.DEFAULTS[key]) for key in keys}
        merged, errors, rev = gbf_cdp.apply_config(
            values, save=True, path=gbf_config.config_path())
        if errors:
            self._error(400, '還原預設失敗', extra={'fields': errors})
            return
        RT.emit('控制台：已還原 %d 項設定為預設值' % len(keys))
        self._json({'ok': True, 'rev': rev, 'values': json_values()})

    # ---- 執行控制 ----
    def api_start(self):
        body = self._body()
        ok, error = SESSIONS.start(body)
        if not ok:
            self._error(409, error)
            return
        RT.emit('控制台：收到開始指令（%s）'
                % ('dry-run' if body.get('dry') else '正式執行'))
        self._json({'ok': True, 'started_at': time.time()})

    def api_one_cycle(self):
        """一鍵單次／循環流程：開指定網址 → OK → FULL AUTO 到 TURN 2 → menu → 撤退。

        這是獨立的安全測試流程，不沿用控制頁那些持久化勾選（例如 dry run）；
        固定 no_cleanup，避免順便清未確認バトル或做其他輸入。
        """
        body = self._body()
        loop = body.get('loop', False) is True
        raw_url = body.get('url')
        if raw_url in (None, ''):
            target_url = gbf_cdp.ONE_CYCLE_URL
        else:
            target_url = gbf_cdp.normalize_one_cycle_url(raw_url)
            if not target_url:
                self._error(400, '目標網址格式不允許；只接受 '
                                 'https://game.granbluefantasy.jp/#quest/supporter/<關卡ID>/<難度>')
                return
        ok, error = SESSIONS.start({'one_cycle': True, 'one_cycle_loop': loop,
                                    'one_cycle_url': target_url, 'no_cleanup': True})
        if not ok:
            self._error(409, error)
            return
        RT.emit('控制台：收到%s指令（進場 → FULL AUTO 到 TURN 2 → 撤退 → Next）'
                % ('循環流程' if loop else '單次流程'))
        self._json({'ok': True, 'loop': loop, 'url': target_url, 'started_at': time.time()})

    def api_stop(self):
        body = self._body()
        mode = str(body.get('mode') or 'safe').lower()
        mode = 'now' if mode in ('now', 'force', 'immediate') else 'safe'
        ok, error = SESSIONS.stop(mode)
        if not ok:
            self._error(409, error)
            return
        RT.emit('控制台：收到停止指令（%s）'
                % ('立即停止' if mode == 'now' else '安全停止（做完這輪）'))
        self._json({'ok': True, 'mode': mode})

    def api_pause(self):
        body = self._body()
        paused = bool(body.get('paused', True))
        ok, error = SESSIONS.pause(paused)
        if not ok:
            self._error(409, error)
            return
        RT.emit('控制台：%s' % ('已暫停（不會再送出新的輸入）' if paused else '已恢復'))
        self._json({'ok': True, 'paused': paused})

    def api_shutdown(self):
        """關閉控制台伺服器（隱形啟動時，網頁的「結束控制台」按鈕就是 Ctrl+C）。"""
        httpd = self.server
        self._json({'ok': True, 'message': '控制台即將關閉'})

        def _bye():
            time.sleep(0.35)              # 先讓上面的回應送出去
            try:
                if SESSIONS.running:
                    RT.request_stop('now')
                    SESSIONS.wait(15)
            except Exception:
                pass
            try:
                httpd.shutdown()
            except Exception:
                pass

        threading.Thread(target=_bye, daemon=True).start()

    # ---- Chrome ----
    def api_chrome_targets(self):
        info = gbf_cdp.chrome_targets(port=RT.chrome.get('port'))
        info['ok'] = True
        self._json(info)


_ROUTES = {
    ('GET', '/api/state'): Handler.api_state,
    ('GET', '/api/events'): Handler.api_events,
    ('GET', '/api/log'): Handler.api_log,
    ('GET', '/api/log/file'): Handler.api_log_file,
    ('GET', '/api/log/download'): Handler.api_log_download,
    ('POST', '/api/log/mark'): Handler.api_log_mark,
    ('GET', '/api/config'): Handler.api_config_get,
    ('POST', '/api/config'): Handler.api_config_set,
    ('POST', '/api/config/reset'): Handler.api_config_reset,
    ('POST', '/api/start'): Handler.api_start,
    ('POST', '/api/one_cycle'): Handler.api_one_cycle,
    ('POST', '/api/stop'): Handler.api_stop,
    ('POST', '/api/pause'): Handler.api_pause,
    ('POST', '/api/shutdown'): Handler.api_shutdown,
    ('GET', '/api/chrome/targets'): Handler.api_chrome_targets,
}


# ===================== 啟動 =====================
class ConsoleHTTPServer(ThreadingHTTPServer):
    """控制台用的 HTTP server：同一個 port 只准一個 console 綁。

    Windows 的 SO_REUSEADDR 語意和 Unix 不同：兩個 process 都設了它，就可以
    一起 bind、listen 同一個 port。兩個 console 的 token 不同，瀏覽器的請求
    被送進另一台時就會看到 401。所以這裡明關 reuse，讓第二個 console 真的
    bind 失敗，pick_port() 才會往下找下一個 port。
    """

    allow_reuse_address = False
    allow_reuse_port = False


def pick_port(want, host='127.0.0.1', tries=20):
    """想要的 port 被占用就往下找一個（回傳第一個真的能 bind 的）。"""
    for offset in range(tries):
        port = want + offset
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((host, port))
            return port
        except OSError:
            continue
        finally:
            probe.close()
    raise SystemExit('port %d ~ %d 都被占用了，請用 --port 換一組' % (want, want + tries - 1))


def serve(port=None, token=None, open_browser=True, verbose=False, config=None):
    gbf_cdp.load_config(config)
    token = token or secrets.token_urlsafe(24)
    host = '127.0.0.1'
    port = pick_port(int(port or DEFAULT_PORT), host)

    httpd = ConsoleHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.token = token
    httpd.verbose = verbose

    url = 'http://%s:%d/?t=%s' % (host, port, token)
    print('=' * 68)
    print(' GBF 控制台')
    print('   網址：%s' % url)
    print('   （這條網址帶有存取權杖，等於本機控制權，請不要貼給別人）')
    print('   停止伺服器：Ctrl+C')
    print('=' * 68)
    sys.stdout.flush()

    # pythonw 沒有 console 可看網址；把帶 token 的完整網址留在 repo 裡，分頁關掉也找得回來。
    try:
        with open(os.path.join(HERE, 'webui_url.txt'), 'w', encoding='utf-8') as f:
            f.write(url + '\n')
    except OSError as e:
        print('（無法寫入 webui_url.txt：%r）' % (e,))

    if open_browser:
        threading.Thread(target=lambda: _open(url), daemon=True).start()

    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print('\n收到 Ctrl+C -> 結束中')
        if SESSIONS.running:
            RT.request_stop('now')
            print('已要求背景執行停止，最多等 15 秒…')
            if not SESSIONS.wait(15):
                print('！背景執行沒有在時限內收尾（Ctrl+C 兩次可以直接結束）')
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
        print('控制台已結束')
    return url


def _open(url):
    time.sleep(0.4)
    try:
        webbrowser.open(url)
    except Exception as e:
        print('（自動開瀏覽器失敗，請自己貼上面那條網址：%r）' % (e,))


def _ensure_std_streams():
    """pythonw 啟動時 sys.stdout／sys.stderr 是 None，print 會直接拋錯。

    GBF控制台.bat 是用 pythonw 背景啟動（沒有 console）；把兩個 stream 接到
    webui_startup.log，啟動訊息與 traceback 才不會消失、程式也不會一印就死。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        stream = open(os.path.join(HERE, 'webui_startup.log'), 'a', encoding='utf-8',
                      errors='replace')
    except OSError:
        stream = open(os.devnull, 'w', encoding='utf-8')
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def main(argv=None):
    _ensure_std_streams()
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    parser = argparse.ArgumentParser(
        description='GBF 控制台（本機 Web UI；只用標準庫，不新增 pip 套件）')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT,
                        help='要用的 port（被占用會自動往下找，預設 %d）' % DEFAULT_PORT)
    parser.add_argument('--no-browser', action='store_true', help='不要自動開瀏覽器')
    parser.add_argument('--token', help='固定存取權杖（除錯用；預設每次隨機）')
    parser.add_argument('--config', help='設定檔路徑（預設 ./config.json）')
    parser.add_argument('--verbose', action='store_true', help='印出每個 HTTP 請求')
    args = parser.parse_args(argv)
    serve(port=args.port, token=args.token, open_browser=not args.no_browser,
          verbose=args.verbose, config=args.config)


if __name__ == '__main__':
    main()
