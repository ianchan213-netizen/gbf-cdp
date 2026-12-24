# -*- coding: utf-8 -*-
"""極簡 Chrome DevTools Protocol (CDP) client —— 只用標準庫。

為什麼要自己寫 WebSocket：目標機只有 Pillow + numpy，不想多裝 pip 套件
（`websocket-client` / `websockets` 都沒有裝）。RFC 6455 客戶端只需要
handshake + frame masking，這個檔案全部自己做。

安全設計（與 gbf-auto 分開的獨立版本）：
- **絕對不會呼叫 `Runtime.enable` / `Page.enable`**。
  `Runtime.enable` 會裝 console 攔截器，是最經典的「有 CDP 掛著」偵測手法
  （頁面用 `console.debug` getter 一 fire 就知道）。
  `Runtime.evaluate`、`Input.dispatchMouseEvent`、`Page.captureScreenshot`、
  `Page.getLayoutMetrics`、`Page.reload`、`Page.navigate` 不 enable domain 也能使用。
- 不會用 `--enable-automation`（那條「Chrome is being controlled…」橫幅 = 等於自行暴露身分）。
- debug port 每次隨機（不用 9222），避免被掃描 localhost 固定 port。
"""

import base64
import hashlib
import json
import os
import random
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.request

WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
WS_MAX_FRAME = 16 * 1024 * 1024
WS_MAX_MESSAGE = 64 * 1024 * 1024

DEFAULT_URL = 'https://game.granbluefantasy.jp/'
URL_MARKER = 'granbluefantasy'
TITLE_MARKERS = ('グランブルー', 'Granblue Fantasy', 'Granblue')


class CDPError(RuntimeError):
    def __init__(self, method, error):
        self.method = method
        self.error = error
        super().__init__('%s failed: %s' % (method, json.dumps(error)[:400]))


class CDPCancelled(Exception):
    """本機立即停止要求取消了等待中的 CDP 回應。"""


# ============================ WebSocket (RFC 6455) ============================

class WebSocket(object):
    def __init__(self, url, timeout=30.0):
        if not url.startswith('ws://'):
            raise ValueError('only ws:// is supported: %r' % (url,))
        rest = url[5:]
        hostport, _, path = rest.partition('/')
        host, _, port = hostport.partition(':')
        self.path = '/' + path
        self._send_lock = threading.Lock()
        self._buf = b''
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        request = (
            'GET %s HTTP/1.1\r\n'
            'Host: %s:%s\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            'Sec-WebSocket-Key: %s\r\n'
            'Sec-WebSocket-Version: 13\r\n'
            '\r\n'
        ) % (self.path, host, port, key)
        self.sock.sendall(request.encode('ascii'))
        header = self._read_until(b'\r\n\r\n')
        status = header.split(b'\r\n', 1)[0].decode('latin-1', 'replace')
        if ' 101' not in status:
            raise ConnectionError('websocket handshake failed: %s' % status)
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        if ('sec-websocket-accept: ' + expected.lower()).encode('ascii') not in header.lower():
            raise ConnectionError('websocket handshake: bad Sec-WebSocket-Accept')

    # ---- raw socket helpers ----
    def _read_until(self, marker):
        while marker not in self._buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError('websocket closed during handshake')
            self._buf += chunk
        end = self._buf.index(marker) + len(marker)
        out, self._buf = self._buf[:end], self._buf[end:]
        return out

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError('websocket closed')
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self):
        head = self._read_exact(2)
        fin = bool(head[0] & 0x80)
        if head[0] & 0x70:
            raise ConnectionError('websocket reserved bits are not supported')
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack('>H', self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack('>Q', self._read_exact(8))[0]
            if length & (1 << 63):
                raise ConnectionError('invalid websocket frame length')
        if masked:
            raise ConnectionError('server websocket frames must not be masked')
        if length > WS_MAX_FRAME:
            raise ConnectionError('websocket frame exceeds size limit')
        if opcode not in (0x0, 0x1, 0x2, 0x8, 0x9, 0xA):
            raise ConnectionError('invalid websocket opcode %d' % opcode)
        if opcode >= 0x8 and (not fin or length > 125):
            raise ConnectionError('invalid websocket control frame')
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(length) if length else b''
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def _send_frame(self, opcode, payload):
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 65536:
            header += bytes([0x80 | 126]) + struct.pack('>H', length)
        else:
            header += bytes([0x80 | 127]) + struct.pack('>Q', length)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(header + mask + masked)

    # ---- public ----
    def send_text(self, text):
        self._send_frame(0x1, text.encode('utf-8'))

    def recv_message(self):
        """回傳一條完整文字訊息；收到 close 就回傳 None。"""
        chunks = []
        message_opcode = None
        message_size = 0
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x8:
                try:
                    self._send_frame(0x8, b'')
                except Exception:
                    pass
                return None
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                if message_opcode is not None:
                    raise ConnectionError('new websocket message before continuation ended')
                if opcode != 0x1:
                    raise ConnectionError('binary websocket messages are not supported')
                message_opcode = opcode
                chunks = [payload]
                message_size = len(payload)
            elif opcode == 0x0:
                if message_opcode is None:
                    raise ConnectionError('unexpected websocket continuation frame')
                chunks.append(payload)
                message_size += len(payload)
            else:
                raise ConnectionError('unexpected websocket opcode %d' % opcode)
            if message_size > WS_MAX_MESSAGE:
                raise ConnectionError('websocket message exceeds size limit')
            if fin:
                try:
                    return b''.join(chunks).decode('utf-8')
                except UnicodeDecodeError as exc:
                    raise ConnectionError('websocket text message is not valid UTF-8') from exc

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# ================================ CDP session ================================

class CDP(object):
    def __init__(self, ws_url, timeout=30.0):
        self.ws = WebSocket(ws_url, timeout=timeout)
        self.timeout = timeout
        self._cv = threading.Condition()
        self._pending = {}
        self._events = {}
        self._next_id = 1
        self._closed = False
        self._error = None
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    @property
    def closed(self):
        with self._cv:
            return self._closed

    def _read_loop(self):
        try:
            while True:
                raw = self.ws.recv_message()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                mid = msg.get('id')
                with self._cv:
                    if mid is not None and mid in self._pending:
                        self._pending[mid] = msg
                    elif mid is None:
                        method = msg.get('method') or ''
                        self._events.setdefault(method, []).append(msg)
                    self._cv.notify_all()
        except Exception as e:          # noqa: BLE001 - 連線斷了要通知所有等待者
            with self._cv:
                self._error = e
        finally:
            with self._cv:
                self._closed = True
                self._cv.notify_all()

    def send(self, method, params=None, timeout=None, cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise CDPCancelled('CDP %s cancelled before send' % method)
        with self._cv:
            if self._closed:
                raise ConnectionError('CDP 連線已斷：%r' % (self._error,))
            mid = self._next_id
            self._next_id += 1
            self._pending[mid] = None
        payload = json.dumps({'id': mid, 'method': method, 'params': params or {}})
        self.ws.send_text(payload)
        deadline = time.time() + (timeout or self.timeout)
        with self._cv:
            while self._pending.get(mid) is None:
                if cancel_event is not None and cancel_event.is_set():
                    self._pending.pop(mid, None)
                    raise CDPCancelled('CDP %s wait cancelled by immediate stop' % method)
                if self._closed:
                    self._pending.pop(mid, None)
                    raise ConnectionError('CDP 連線斷了（%s）：%r' % (method, self._error))
                remaining = deadline - time.time()
                if remaining <= 0:
                    self._pending.pop(mid, None)
                    raise TimeoutError('CDP %s 等 %.0fs 都沒有回應' % (method, timeout or self.timeout))
                self._cv.wait(min(0.05, remaining))
            msg = self._pending.pop(mid)
        if 'error' in msg:
            raise CDPError(method, msg['error'])
        return msg.get('result', {})

    def evaluate(self, expression, timeout=None, cancel_event=None):
        """Runtime.evaluate；不會 Runtime.enable。"""
        result = self.send('Runtime.evaluate', {
            'expression': expression,
            'returnByValue': True,
            'awaitPromise': False,
            'userGesture': False,
        }, timeout, cancel_event=cancel_event)
        details = result.get('exceptionDetails')
        if details:
            raise RuntimeError('JS 執行出錯：%s' % json.dumps(details)[:300])
        value = (result.get('result') or {}).get('value')
        return value

    def events(self, method):
        with self._cv:
            items = self._events.pop(method, [])
        return items

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ============================ Chrome discovery / launch ============================

def http_json(port, path, timeout=5.0):
    url = 'http://127.0.0.1:%d%s' % (int(port), path)
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8', 'replace'))


def port_alive(port, timeout=2.0):
    try:
        data = http_json(port, '/json/version', timeout=timeout)
        return bool(data.get('webSocketDebuggerUrl'))
    except Exception:
        return False


def list_targets(port):
    return http_json(port, '/json/list') or []


def find_gbf_target(port, url_marker=URL_MARKER, title_markers=TITLE_MARKERS):
    """選擇 GBF 的分頁。url 對不上就退而用標題對。"""
    pages = [t for t in list_targets(port) if t.get('type') == 'page']
    for t in pages:
        if url_marker and url_marker in (t.get('url') or ''):
            return t
    for t in pages:
        title = t.get('title') or ''
        if any(m in title for m in title_markers):
            return t
    return None


def free_port(low=20000, high=60000, tries=30):
    for _ in range(tries):
        port = random.randint(low, high)
        with socket.socket() as s:
            try:
                s.bind(('127.0.0.1', port))
            except OSError:
                continue
        return port
    raise RuntimeError('找不到可用 port')


def find_chrome():
    candidates = [
        os.path.expandvars(r'%ProgramFiles%\Google\Chrome\Application\chrome.exe'),
        os.path.expandvars(r'%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe'),
        os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe'),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def default_profile_dir():
    return os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\User Data')


def chrome_running():
    """有沒有 chrome.exe 在執行（用來判斷 debug flag 會不會被單一實例吸收）。"""
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq chrome.exe', '/NH'],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        return False
    return b'chrome.exe' in (out.stdout or b'')


# 「這個 script 自己開的」Chrome process。沿用既有 instance 的情況不會記在這裡。
_LAUNCHED = {'proc': None}


def launch_chrome(port, profile_dir=None, url=DEFAULT_URL, chrome=None, extra=(), detach=True):
    """開一個帶 debug port 的 Chrome。

    不會加 --enable-automation／--headless。加了一堆 disable-background-* 旗標，
    是要讓分頁在背景／被遮住時不會被 Chrome 節流（renderer 停了就截不到畫面）。
    回傳 Popen（呼叫者想收拾就先 terminate 它）。

    debug port 明確綁 loopback（--remote-debugging-address=127.0.0.1），
    不依賴 Chrome 的預設值；開出去的 process 會記在 _LAUNCHED，讓呼叫者可以
    用 kill_launched_chrome() 收拾「自己開的那一個」。

    detach=True：讓 Chrome 不會跟著這個 console／父 process 一起死
    （Windows 上要 CREATE_BREAKAWAY_FROM_JOB，否則父 process 結束時 job object
    會連 Chrome 一起殺；實測過：不 detach 的話 Chrome 一完成 command 就消失）。
    """
    chrome = chrome or find_chrome()
    if not chrome:
        raise RuntimeError('找不到 chrome.exe')
    profile_dir = profile_dir or default_profile_dir()
    args = [
        chrome,
        '--remote-debugging-port=%d' % port,
        '--remote-debugging-address=127.0.0.1',
        '--user-data-dir=%s' % profile_dir,
        '--no-first-run',
        '--no-default-browser-check',
        '--disable-background-timer-throttling',
        '--disable-renderer-backgrounding',
        '--disable-backgrounding-occluded-windows',
        '--disable-features=CalculateNativeWinOcclusion',
    ]
    args += list(extra)
    args.append(url)
    flags = 0
    if detach and os.name == 'nt':
        flags = 0x00000008 | 0x01000000          # DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB
    try:
        proc = subprocess.Popen(args, close_fds=True, creationflags=flags)
    except OSError:
        # job object 不准 breakaway：退回做普通 spawn
        proc = subprocess.Popen(args, close_fds=True)
    _LAUNCHED['proc'] = proc
    return proc


def kill_launched_chrome(timeout=8.0):
    """收拾本次啟動的 Chrome；回傳 True 代表真的殺了一個 process。

    只處理「我們自己 spawn 的」那一個：
    - 如果那個 process 早就結束（例如單一實例機制把命令交棒給既有 Chrome，
      我們 spawn 的 process 會立刻退出），poll() 不是 None -> 什麼都不做，
      絕對不會誤殺你原本開著的 Chrome。
    - Windows 上用 taskkill /T 連子 process 一起收乾淨。
    """
    proc = _LAUNCHED.get('proc')
    _LAUNCHED['proc'] = None
    if proc is None:
        return False
    try:
        if proc.poll() is not None:
            return False
    except Exception:
        return False
    pid = getattr(proc, 'pid', None)
    if pid is None:
        return False
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=timeout)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            return False
    try:
        proc.wait(timeout=timeout)
    except Exception:
        pass
    return True


def wait_debug_port(port, timeout=45.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_alive(port):
            return True
        time.sleep(0.4)
    return False


def read_active_port(profile_dir):
    """Chrome 會在 user-data-dir 寫下 `DevToolsActivePort`（第一行 = debug port）。

    用來處理「同一個 profile 已經有 Chrome 開著」的情況：這樣再開新 instance
    只會交給現有那個，新 port 永遠不會 listen，但舊那個其實已經可以使用。
    """
    path = os.path.join(profile_dir or default_profile_dir(), 'DevToolsActivePort')
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            return int((f.readline() or '').strip())
    except Exception:
        return None


def find_debug_port_for_profile(profile_dir):
    """在執行中的 chrome.exe 命令行找有沒有哪個正在使用這個 profile 又帶 debug port。

    實測場景：關了 console 之後 Chrome 還生存著，下次再開 bat 時新 instance 只會
    交給舊那個（新 port 永遠不 listen）—— 所以一定要能找到舊 port。
    """
    if os.name != 'nt':
        return None
    try:
        out = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
             "Select-Object -ExpandProperty CommandLine"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)
    except Exception:
        return None
    text = (out.stdout or b'').decode('utf-8', 'replace')
    target = os.path.abspath(profile_dir).replace('/', '\\').lower()
    for line in text.splitlines():
        low = line.replace('/', '\\').lower()
        if '--remote-debugging-port=' not in low or target not in low:
            continue
        match = re.search(r'--remote-debugging-port=(\d+)', line)
        if match:
            return int(match.group(1))
    return None


def find_bookmark_url(name, profile_dir=None):
    """在 Chrome 書籤檔找同名書籤的 URL（gbf-auto 用 UIA 點擊「本」，CDP 版無法點擊瀏覽器 UI）。"""
    root = profile_dir or default_profile_dir()
    if not os.path.isdir(root):
        return None
    paths = []
    for entry in sorted(os.listdir(root)):
        candidate = os.path.join(root, entry, 'Bookmarks')
        if os.path.isfile(candidate):
            paths.append(candidate)
    paths.append(os.path.join(root, 'Bookmarks'))
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                data = json.load(f)
        except Exception:
            continue
        found = _walk_bookmarks(data.get('roots') or {}, name)
        if found:
            return found
    return None


def _walk_bookmarks(node, name):
    if isinstance(node, dict):
        if node.get('type') == 'url' and (node.get('name') or '').strip() == name:
            return node.get('url')
        for child in (node.get('children') or []):
            found = _walk_bookmarks(child, name)
            if found:
                return found
        for key in ('bookmark_bar', 'other', 'synced'):
            if key in node:
                found = _walk_bookmarks(node[key], name)
                if found:
                    return found
    elif isinstance(node, list):
        for child in node:
            found = _walk_bookmarks(child, name)
            if found:
                return found
    return None
