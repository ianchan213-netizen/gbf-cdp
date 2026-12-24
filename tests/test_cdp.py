# -*- coding: utf-8 -*-
"""離線測試：不需要 Chrome、不需要遊戲、不會移動滑鼠。

- 真的開一個 localhost 假 WebSocket server 來驗證 CDP client 的 handshake／framing／
  id 對應（所以 `cdp.py` 不是「只在真 Chrome 試過」）
- 掃 source 確認幾個反偵測前提（不呼叫 Runtime.enable、不加 --enable-automation、
  沒有固定 9222 port）
- 驗遊戲邏輯（HP 門檻、最大3つ彈窗、未確認バトル、DOM 回合讀取、座標／selector click）
"""
import ast
import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cdp          # noqa: E402
import gbf_config   # noqa: E402
import gbf_cdp as g  # noqa: E402
import gbf_runtime  # noqa: E402


# ===================== 假 Chrome / 假 WebSocket =====================
class _Conn(object):
    """假 server 看 client frame（client 一定要 masked）。"""

    def __init__(self, conn):
        self.conn = conn
        self.buf = b''

    def read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.conn.recv(65536)
            if not chunk:
                raise ConnectionError('closed')
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def read_frame(self):
        head = self.read_exact(2)
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack('>H', self.read_exact(2))[0]
        elif length == 127:
            length = struct.unpack('>Q', self.read_exact(8))[0]
        mask = self.read_exact(4) if masked else None
        payload = self.read_exact(length) if length else b''
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload, masked

    def send_frame(self, opcode, payload, chunks=1):
        """server -> client：不會 mask。chunks>1 會故意切開幾段 sendall，考驗 client 緩衝。"""
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([length])
        elif length < 65536:
            header += bytes([126]) + struct.pack('>H', length)
        else:
            header += bytes([127]) + struct.pack('>Q', length)
        raw = header + payload
        if chunks <= 1:
            self.conn.sendall(raw)
            return
        step = max(1, len(raw) // chunks)
        for i in range(0, len(raw), step):
            self.conn.sendall(raw[i:i + step])
            time.sleep(0.02)


class FakeChrome(threading.Thread):
    def __init__(self, handler):
        super(FakeChrome, self).__init__(daemon=True)
        self.handler = handler
        self.error = None
        self.done = threading.Event()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(('127.0.0.1', 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]

    def url(self, page_id='TESTPAGE'):
        return 'ws://127.0.0.1:%d/devtools/page/%s' % (self.port, page_id)

    def run(self):
        try:
            conn, _ = self.srv.accept()
            with conn:
                data = b''
                while b'\r\n\r\n' not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        raise ConnectionError('client 未 handshake 就斷線')
                    data += chunk
                key = re.search(rb'Sec-WebSocket-Key: (\S+)', data).group(1)
                accept = base64.b64encode(
                    hashlib.sha1(key + cdp.WS_GUID.encode('ascii')).digest()).decode('ascii')
                conn.sendall((
                    'HTTP/1.1 101 Switching Protocols\r\n'
                    'Upgrade: websocket\r\n'
                    'Connection: Upgrade\r\n'
                    'Sec-WebSocket-Accept: %s\r\n\r\n' % accept).encode('ascii'))
                self.handler(_Conn(conn))
        except Exception as e:                    # noqa: BLE001
            self.error = e
        finally:
            self.done.set()
            self.srv.close()


# ===================== WebSocket / CDP client =====================
class WebSocketTests(unittest.TestCase):
    def test_rejects_oversized_and_malformed_frames_before_reading_payload(self):
        class FakeSocket(object):
            def __init__(self, data):
                self.data = data

            def recv(self, size):
                out, self.data = self.data[:size], self.data[size:]
                return out

        ws = cdp.WebSocket.__new__(cdp.WebSocket)
        ws._buf = b''
        ws.sock = FakeSocket(bytes([0x81, 0x7f]) + struct.pack('>Q', cdp.WS_MAX_FRAME + 1))
        with self.assertRaisesRegex(ConnectionError, 'size limit'):
            ws._read_frame()

        ws._buf = b''
        ws.sock = FakeSocket(bytes([0x81, 0x80]))  # server frames must not be masked
        with self.assertRaisesRegex(ConnectionError, 'must not be masked'):
            ws._read_frame()

    def test_rejects_invalid_fragment_sequences_and_utf8(self):
        ws = cdp.WebSocket.__new__(cdp.WebSocket)
        ws._read_frame = lambda: (True, 0x0, b'x')
        with self.assertRaisesRegex(ConnectionError, 'unexpected websocket continuation'):
            ws.recv_message()

        ws._read_frame = lambda: (True, 0x1, b'\xff')
        with self.assertRaisesRegex(ConnectionError, 'valid UTF-8'):
            ws.recv_message()

    def test_handshake_masking_and_split_frames(self):
        seen = {}

        def handler(c):
            fin, opcode, payload, masked = c.read_frame()
            seen['client'] = (fin, opcode, payload, masked)
            body = ('A' * 300).encode('utf-8')       # 需要 16-bit 長度
            c.send_frame(0x1, body, chunks=3)        # 切三段 TCP 送出，考驗 _read_exact

        server = FakeChrome(handler)
        server.start()
        ws = cdp.WebSocket(server.url())
        try:
            ws.send_text('hi')
            self.assertEqual(ws.recv_message(), 'A' * 300)
        finally:
            ws.close()
        self.assertTrue(server.done.wait(5))
        self.assertIsNone(server.error)
        fin, opcode, payload, masked = seen['client']
        self.assertTrue(fin)
        self.assertEqual(opcode, 0x1)
        self.assertEqual(payload, b'hi')
        self.assertTrue(masked, 'client frame 一定要 mask')

    def test_ping_is_answered_and_close_returns_none(self):
        def handler(c):
            c.send_frame(0x9, b'ping')               # ping
            c.read_frame()                           # client 應該回 pong
            c.send_frame(0x8, b'')                   # close
            time.sleep(0.3)                          # 等 client 讀完 close 再收線

        server = FakeChrome(handler)
        server.start()
        ws = cdp.WebSocket(server.url())
        try:
            self.assertIsNone(ws.recv_message())
        finally:
            ws.close()
        self.assertTrue(server.done.wait(5))


class CDPSessionTests(unittest.TestCase):
    def test_id_correlation_events_and_errors(self):
        def handler(c):
            for index in range(2):                    # 收兩個 request：正常 + Boom
                _, _, payload, _ = c.read_frame()
                request = json.loads(payload)
                if index == 0:
                    c.send_frame(0x1, json.dumps({'method': 'Page.frameNavigated',
                                                  'params': {'frame': 'x'}}).encode())
                    c.send_frame(0x1, json.dumps({'id': request['id'], 'result': {
                        'result': {'type': 'string', 'value': 'hi'}}}).encode())
                else:
                    c.send_frame(0x1, json.dumps({'id': request['id'], 'error': {
                        'code': -32000, 'message': 'nope'}}).encode())
            time.sleep(0.2)

        server = FakeChrome(handler)
        server.start()
        session = cdp.CDP(server.url())
        try:
            self.assertEqual(session.evaluate('1+1'), 'hi')
            events = []
            for _ in range(50):
                events = session.events('Page.frameNavigated')   # events() 會 pop，所以要保留
                if events:
                    break
                time.sleep(0.02)
            self.assertEqual(len(events), 1)
            with self.assertRaises(cdp.CDPError):
                session.send('Boom')
        finally:
            session.close()
        self.assertTrue(server.done.wait(5))
        self.assertIsNone(server.error)

    def _code_strings(self, name):
        """只用 AST 抽出真正的 string literal（不受 docstring／註解影響）。"""
        with open(os.path.join(ROOT, name), 'r', encoding='utf-8') as f:
            tree = ast.parse(f.read())
        return [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]

    def test_no_domain_enable_anywhere(self):
        for name in ('cdp.py', 'gbf_cdp.py'):
            with open(os.path.join(ROOT, name), 'r', encoding='utf-8') as f:
                tree = ast.parse(f.read())
            sent = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                        and node.func.attr in ('send', 'evaluate'):
                    for arg in node.args[:1]:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            sent.append(arg.value)
            self.assertNotIn('Runtime.enable', sent, '%s 不應該 enable Runtime' % name)
            self.assertNotIn('Page.enable', sent, '%s 不應該 enable Page' % name)
            self.assertNotIn('DOM.enable', sent, '%s 不應該 enable DOM' % name)
            self.assertNotIn('Network.enable', sent, '%s 不應該 enable Network' % name)

        cdp_strings = self._code_strings('cdp.py')
        for forbidden in ('--enable-automation', '--headless', '--headless=new',
                          '--disable-blink-features=AutomationControlled'):
            self.assertNotIn(forbidden, cdp_strings, 'cdp.py 不應該加 %s' % forbidden)
        self.assertNotIn('--remote-debugging-port=9222', cdp_strings,
                         '不要用固定 debug port 9222')

        with open(os.path.join(ROOT, 'GBF自動刷本CDP.bat'), 'r', encoding='utf-8') as f:
            bat = f.read()
        self.assertIn('%~dp0', bat)
        self.assertNotIn('aRSir', bat)
        self.assertNotIn('enable-automation', bat)


# ===================== Chrome 探測 helper =====================
class ChromeHelperTests(unittest.TestCase):
    def test_free_port_is_actually_free(self):
        port = cdp.free_port()
        with socket.socket() as s:
            s.bind(('127.0.0.1', port))       # 撞到就代表已佔用 -> OSError
        self.assertTrue(20000 <= port <= 60000)

    def test_launch_chrome_flags(self):
        calls = {}

        class FakePopen(object):
            def __init__(self, args, **kw):
                calls['args'] = args

        real = cdp.subprocess.Popen
        cdp.subprocess.Popen = FakePopen
        try:
            cdp.launch_chrome(45678, profile_dir=r'C:\tmp\profile',
                              chrome=r'C:\chrome.exe', url='https://x/')
        finally:
            cdp.subprocess.Popen = real
        args = calls['args']
        self.assertIn('--remote-debugging-port=45678', args)
        self.assertIn(r'--user-data-dir=C:\tmp\profile', args)
        self.assertNotIn('--enable-automation', args)
        self.assertIn('--disable-backgrounding-occluded-windows', args)
        self.assertEqual(args[-1], 'https://x/')

    def test_bookmark_lookup(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, 'Default'))
            data = {'roots': {'bookmark_bar': {'children': [
                {'type': 'folder', 'name': 'gbf', 'children': [
                    {'type': 'url', 'name': '本', 'url': 'https://game.granbluefantasy.jp/#quest/assist'}]},
                {'type': 'url', 'name': '其他', 'url': 'https://example.com/'}]}}}
            with open(os.path.join(td, 'Default', 'Bookmarks'), 'w', encoding='utf-8') as f:
                json.dump(data, f)
            self.assertEqual(cdp.find_bookmark_url('本', td),
                             'https://game.granbluefantasy.jp/#quest/assist')
            self.assertIsNone(cdp.find_bookmark_url('不存在', td))


# ===================== 遊戲邏輯（DOM 版） =====================
LIST_TXT = '救援依頼一覧\n新着マルチ\n救援検索\nシエテＨＬ\n1/6\n00:30:00\nalphaからの救援依頼\n'

MAX3_TXT = ('救援依頼一覧\n新着マルチ\n救援検索\n注意事項\n'
            'マルチバトル\n救援できるマルチバトルは最大3つまでです。\nOK\n')

RESULT_TXT = 'QUEST RESULT\n救援依頼一覧へ\n獲得経験値\n'


class FakeTab(object):
    """假 CDP：按 JS 特徵回傳不同結果。"""

    def __init__(self, texts=None, url='https://game.granbluefantasy.jp/#quest/assist',
                 title='グランブルーファンタジー', battle=None, cards=None, points=None):
        self.texts = list(texts or [])
        self.url = url
        self.title = title
        self.battle = battle
        self.cards = cards or []
        self.points = points or {}
        self.expressions = []
        self.sent = []
        self.closed = False
        self.time_origin = 1000.0      # 換 document 時要變（見 send('Page.reload')）

    def evaluate(self, expression, timeout=None):
        self.expressions.append(expression)
        if 'performance.timeOrigin' in expression:
            return self.time_origin
        # 新版把「讀網址」與「讀標題」合併成一次呼叫（GBF_INFO_JS），
        # 這裡要排在單獨的 location.href / document.title 之前判斷。
        if 'location.href' in expression and 'document.title' in expression:
            return {'url': self.url, 'title': self.title}
        if 'location.href' in expression:
            return self.url
        if 'document.title' in expression:
            return self.title
        if 'innerText' in expression:
            return self.texts.pop(0) if self.texts else ''
        if 'num-info' in expression:                     # BATTLE_JS
            return self.battle
        if 'btn-multi-raid' in expression:               # CARDS_JS / card point
            return self.cards
        if 'data-buton-name' in expression or 'querySelector(__SEL__' in expression:
            for key, value in self.points.items():
                if key in expression:
                    return value
            return None
        if 'querySelector' in expression:                # POINT_JS
            for key, value in self.points.items():
                if key in expression:
                    return value
            return None
        return None

    def send(self, method, params=None, timeout=None):
        self.sent.append((method, params))
        if method == 'Page.reload':
            self.time_origin += 1.0    # reload = 新 document
        return {}

    def close(self):
        self.closed = True


class GameLogicTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB
        self._vp = g._VP[0]
        self._list_url = g.LIST_URL
        self._preset = g.ASSIST_PRESET
        g._VP[0] = (646, 972)
        g.LIST_URL = 'https://game.granbluefantasy.jp/#quest/assist'
        g.ASSIST_PRESET = 4

    def tearDown(self):
        g.TAB = self._tab
        g._VP[0] = self._vp
        g.LIST_URL = self._list_url
        g.ASSIST_PRESET = self._preset

    # ---- 輸入 ----
    def test_click_sends_full_trusted_mouse_sequence_in_viewport(self):
        tab = FakeTab()
        g.TAB = tab
        g._MOUSE[0], g._MOUSE[1] = 300, 300
        self.assertTrue(g.click_viewport(300, 400))
        types = [p['type'] for _, p in tab.sent]
        self.assertEqual(types[-3:], ['mouseMoved', 'mousePressed', 'mouseReleased'])
        self.assertIn('mouseMoved', types[:-3])          # 有 hover 路徑，不是瞬間跳
        for _, params in tab.sent:
            self.assertEqual(params['pointerType'], 'mouse')
            self.assertLessEqual(params['x'], 646)
            self.assertLessEqual(params['y'], 972)
        self.assertEqual(tab.sent[-1][1]['buttons'], 0)
        self.assertEqual(tab.sent[-2][1]['buttons'], 1)

    def test_click_is_blocked_when_not_gbf_tab(self):
        tab = FakeTab(url='https://example.com/')
        g.TAB = tab
        self.assertFalse(g.click_viewport(300, 400))
        self.assertEqual([m for m, _ in tab.sent], [])

    def test_click_data_name_uses_game_attribute(self):
        tab = FakeTab(points={'data-buton-name': {'x': 410, 'y': 447}})
        g.TAB = tab
        self.assertTrue(g.click_data_name('救援依頼一覧へ'))
        self.assertTrue(any('data-buton-name' in e and '救援依頼一覧へ' in e
                            for e in tab.expressions))

    def test_click_is_clamped_into_viewport(self):
        tab = FakeTab()
        g.TAB = tab
        g.click_viewport(10000, 10000)
        for _, params in tab.sent:
            self.assertLessEqual(params['x'], 646)
            self.assertLessEqual(params['y'], 972)

    def test_captcha_text_raises_and_stops(self):
        tab = FakeTab(texts=['Access Verification\nEnter the verification below.'])
        g.TAB = tab
        with self.assertRaises(g.CaptchaDetected):
            g.read_text()

    def test_urgent_notification_plays_repeated_alert_tones(self):
        calls = []
        sound = type('Sound', (), {
            'Beep': staticmethod(lambda frequency, duration: calls.append((frequency, duration)))
        })

        class ImmediateThread(object):
            def __init__(self, target, daemon=False):
                self.target = target

            def start(self):
                self.target()

        with mock.patch.dict(sys.modules, {'winsound': sound}), \
             mock.patch.object(g.threading, 'Thread', ImmediateThread), \
             mock.patch.object(g.sys, 'stdout', io.StringIO()), \
             mock.patch.dict(g.CFG, {'notify_popup': False}):
            g._notify('驗證頁', urgent=True)
        self.assertEqual(len(calls), 12)
        self.assertEqual(calls[0][1], 450)

    # ---- 選卡規則 ----
    def test_hp_thresholds_and_priority(self):
        self.assertTrue(g.ok_cand({'hp': 50, 'count': 2, 'ym': 555}))
        self.assertFalse(g.ok_cand({'hp': 49.9, 'count': 2, 'ym': 555}))
        self.assertTrue(g.ok_cand({'hp': 90, 'count': 5, 'ym': 555}))
        self.assertFalse(g.ok_cand({'hp': 92.0, 'count': 6, 'ym': 555}))
        self.assertFalse(g.ok_cand({'hp': None, 'count': 2}))
        self.assertTrue(g.is_priority_candidate({'count': 1, 'hp': 90.0}))
        self.assertFalse(g.is_priority_candidate({'count': 2, 'hp': 99.0}))

    def test_hp_thresholds_use_capacity_for_full_check(self):
        # 2026-12-24 live：.prt-flees-in 是 1/6、1/18、5/30（不再固定 /6）。
        # 30 人：≤10 → HP50、11–20 → HP70、21–29 → HP90；30/30 滿員。
        self.assertTrue(g.ok_cand({'hp': 50, 'count': 3, 'cap': 30}))
        self.assertFalse(g.ok_cand({'hp': 49.9, 'count': 10, 'cap': 30}))
        self.assertTrue(g.ok_cand({'hp': 50, 'count': 10, 'cap': 30}))
        self.assertTrue(g.ok_cand({'hp': 70, 'count': 11, 'cap': 30}))
        self.assertFalse(g.ok_cand({'hp': 69.9, 'count': 20, 'cap': 30}))
        self.assertTrue(g.ok_cand({'hp': 90, 'count': 21, 'cap': 30}))
        self.assertFalse(g.ok_cand({'hp': 89.9, 'count': 21, 'cap': 30}))
        self.assertFalse(g.ok_cand({'hp': 100, 'count': 30, 'cap': 30}))
        # 18 人：≤6 → HP50、7–12 → HP70、13–17 → HP90；18/18 滿員。
        self.assertTrue(g.ok_cand({'hp': 50, 'count': 6, 'cap': 18}))
        self.assertFalse(g.ok_cand({'hp': 49.9, 'count': 6, 'cap': 18}))
        self.assertTrue(g.ok_cand({'hp': 70, 'count': 12, 'cap': 18}))
        self.assertTrue(g.ok_cand({'hp': 90, 'count': 13, 'cap': 18}))
        self.assertFalse(g.ok_cand({'hp': 100, 'count': 18, 'cap': 18}))
        self.assertFalse(g.ok_cand({'hp': 100, 'count': 0, 'cap': 30}))
        # 6 人與沒有 cap 的舊資料：和以前完全一樣。
        self.assertTrue(g.ok_cand({'hp': 50, 'count': 2, 'cap': 6}))
        self.assertFalse(g.ok_cand({'hp': 49.9, 'count': 2}))
        self.assertTrue(g.ok_cand({'hp': 90, 'count': 5}))
        self.assertFalse(g.ok_cand({'hp': 100, 'count': 6}))

    def test_card_scan_is_width_insensitive_and_reads_capacity(self):
        js = g._js(g.CARDS_JS, raid='邂逅、黒銀の翼HL',
                   card_sel='div.btn-multi-raid', match_name=True)
        self.assertIn("normalize('NFKC')", js)
        self.assertIn('toLowerCase()', js)
        self.assertIn('RAID_NORM', js)
        self.assertIn('const m2 = /([0-9]+)\\s*\\/\\s*([0-9]+)/', js)
        self.assertIn('cap = parseInt(m2[2], 10)', js)
        self.assertIn('count: count, cap: cap', js)

    def test_find_candidate_prefers_priority_then_first_normal(self):
        cards = [
            {'i': 0, 'count': 2, 'hp': 60, 'time': '00:30:00', 'request': 'normal'},
            {'i': 1, 'count': 5, 'hp': 10, 'time': '00:29:00', 'request': 'skip'},
            {'i': 2, 'count': 1, 'hp': 95, 'time': '00:28:00', 'request': 'priority'},
        ]
        g.TAB = FakeTab(cards=cards)
        with mock.patch.object(g, 'scroll_top'), mock.patch.object(g, 'scroll_step', return_value=False), \
             mock.patch.object(g, '_scroll', return_value={'ok': True, 'after': 0, 'max': 0}), \
             mock.patch.object(g, 'log'), mock.patch.object(g.time, 'sleep'):
            cand = g.find_candidate_on_list()
        self.assertEqual(cand['i'], 2)

    def test_find_candidate_falls_back_to_first_normal(self):
        cards = [{'i': 0, 'count': 2, 'hp': 60, 'time': '00:30:00', 'request': 'normal'},
                 {'i': 1, 'count': 1, 'hp': 20, 'time': '00:29:00', 'request': 'lowhp'}]
        g.TAB = FakeTab(cards=cards)
        with mock.patch.object(g, 'scroll_top'), mock.patch.object(g, 'scroll_step', return_value=False), \
             mock.patch.object(g, '_scroll', return_value={'ok': True, 'after': 0, 'max': 0}), \
             mock.patch.object(g, 'log'), mock.patch.object(g.time, 'sleep'):
            cand = g.find_candidate_on_list()
        self.assertEqual(cand['i'], 0)

    # ---- 戰鬥 DOM 狀態 ----
    def test_turn_number_reads_dom_class(self):
        g.TAB = FakeTab(battle={'turn': '2', 'ready': True, 'in_battle': True})
        self.assertEqual(g.turn_number(), 2)
        g.TAB = FakeTab(battle={'turn': None, 'ready': True})
        self.assertIsNone(g.turn_number())

    def test_wait_battle_ready_times_out_without_full_button(self):
        g.TAB = FakeTab(battle={'turn': '1', 'ready': False})
        # 注意：g.time 就是 time 模組本身，所以一定要用 patch.object 讓它自己還原。
        # 另外用單調遞增的 callable，而不是固定長度的 list —— 後者只要多呼叫一次
        # 就會 StopIteration，等於在測試裡埋地雷。
        clock = {'t': 0.0}

        def tick():
            clock['t'] += 10.0
            return clock['t']

        with mock.patch.object(g.time, 'sleep'), \
             mock.patch.object(g.time, 'time', side_effect=tick):
            self.assertIsNone(g.wait_battle_ready(timeout=10))

    # ---- 彈窗 ----
    def test_max3_dialog_detected_even_when_list_text_is_present(self):
        self.assertTrue(g.is_max3_dialog(MAX3_TXT))
        self.assertTrue(g.is_list_screen(MAX3_TXT))     # 這就是舊版空轉的原因
        self.assertFalse(g.is_max3_dialog(LIST_TXT))

    def test_max3_dialog_clicks_then_rests_then_returns_to_list(self):
        """點 OK -> 休息 -> 回列表。

        2026-12 改版：休息由「一次 `time.sleep(175~200)`」改成**可中斷的分段
        等待**（UI 才叫得停，期間才會順便檢查驗證頁），所以這裡改成加總每一段，
        並確認每段都夠短（＝真的可以中斷）。
        """
        order = []
        g.TAB = FakeTab()
        with mock.patch.object(g, 'log'), \
             mock.patch.object(g, 'click_ok',
                               side_effect=lambda *a: order.append(('ok',))), \
             mock.patch.object(g.RT.stop_event, 'wait',
                               side_effect=lambda s: order.append(('sleep', s))), \
             mock.patch.object(g, 'return_to_list',
                               side_effect=lambda *a: order.append(('back',))):
            self.assertTrue(g.dismiss_max3_dialog(MAX3_TXT))
        self.assertEqual(order[0], ('ok',))
        sleeps = [item[1] for item in order if item[0] == 'sleep']
        self.assertTrue(sleeps, '應該至少睡一次')
        self.assertEqual(order[-1], ('back',))
        lo, hi = g.CFG['max3_rest']
        total = sum(sleeps)
        self.assertTrue(lo <= total <= hi, '總休息時間 %.1f 秒應落在 %s~%s' % (total, lo, hi))
        self.assertTrue(all(0 < s <= 10.0 for s in sleeps),
                        '每一段都應該是短分段（這樣才中斷得掉）：%r' % (sleeps,))

    def test_cdp_wait_can_be_cancelled_by_immediate_stop(self):
        session = cdp.CDP.__new__(cdp.CDP)
        session._cv = threading.Condition()
        session._pending = {}
        session._next_id = 1
        session._closed = False
        session._error = None
        session.timeout = 5.0
        session.ws = type('SocketStub', (), {'send_text': lambda self, text: None})()
        cancel = threading.Event()
        timer = threading.Timer(0.03, cancel.set)
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaises(cdp.CDPCancelled):
                session.send('Runtime.evaluate', timeout=5, cancel_event=cancel)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 0.3)

    def test_max3_dialog_ignores_normal_list(self):
        g.TAB = FakeTab()
        with mock.patch.object(g, 'click_ok') as click, \
             mock.patch.object(g.time, 'sleep') as sleep, \
             mock.patch.object(g, 'return_to_list') as back:
            self.assertFalse(g.dismiss_max3_dialog(LIST_TXT))
        click.assert_not_called()
        sleep.assert_not_called()
        back.assert_not_called()

    def test_result_screen_detection(self):
        g.TAB = FakeTab(url='https://game.granbluefantasy.jp/#result_multi/123')
        self.assertTrue(g.is_result_screen('Rank 425'))
        g.TAB = FakeTab(url='https://game.granbluefantasy.jp/#quest/assist')
        self.assertTrue(g.is_result_screen('バトルに勝利！'))
        self.assertTrue(g.is_result_screen('QUEST RESULT'))
        self.assertFalse(g.is_result_screen(LIST_TXT))

    def test_unconfirmed_popup_text_is_recognised(self):
        popup = 'マルチバトル\n未確認バトルを確認して下さい。\nOK'
        self.assertIn('未確認バトルを確認して下さい', popup)

    # ---- 未確認バトル清理 ----
    def test_clear_unclaimed_stops_when_list_is_empty(self):
        tab = FakeTab()
        g.TAB = tab
        with mock.patch.object(g, 'log'), mock.patch.object(g, 'page_url',
                                                           return_value=g.CFG['unclaimed_url']), \
             mock.patch.object(g, 'evaluate', return_value=None):
            self.assertEqual(g.clear_unclaimed(), 0)

    def test_clear_unclaimed_clicks_each_item(self):
        tab = FakeTab()
        g.TAB = tab
        items = [{'x': 304, 'y': 226, 'n': 3, 't': '12/23 23:01 シエテＨＬ'},
                 {'x': 304, 'y': 226, 'n': 2, 't': '12/23 23:00 シエテＨＬ'},
                 None]

        # 只回答「清單項目」那支 JS；其他 evaluate（例如合併讀網址／標題的
        # GBF_INFO_JS）回傳 None，才不會把 items 吃掉。
        def fake_eval(expression, timeout=None):
            if 'btn-multi-raid.lis-raid' in expression:
                return items.pop(0)
            return None

        with mock.patch.object(g, 'log'), mock.patch.object(g, 'page_url',
                                                           return_value=g.CFG['unclaimed_url']), \
             mock.patch.object(g, 'evaluate', side_effect=fake_eval), \
             mock.patch.object(g, 'read_text', return_value=RESULT_TXT), \
             mock.patch.object(g, 'click_data_name', return_value=True), \
             mock.patch.object(g.time, 'sleep'):
            self.assertEqual(g.clear_unclaimed(), 2)


# ===================== 救援設定 1／2／3／4 =====================
class AssistPresetTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB
        self._preset = g.ASSIST_PRESET
        g.TAB = FakeTab()

    def tearDown(self):
        g.TAB = self._tab
        g.ASSIST_PRESET = self._preset

    def test_selector_uses_the_selected_slot(self):
        for n in (1, 2, 3, 4):
            self.assertEqual(g.assist_preset_selector(n),
                             '.btn-search-switch.slot%d' % n)

    def test_raid_names_are_independently_configurable_per_preset(self):
        self.assertEqual(g.assist_raid_name(1), '')
        self.assertEqual(g.assist_raid_name(2), '邂逅、黒銀の翼HL')
        self.assertEqual(g.assist_raid_name(3), '禁望：ナロフィルミダス')
        self.assertEqual(g.assist_raid_name(4), 'シエテＨＬ')
        with mock.patch.dict(g.CFG, {'raid_2': '二號測試', 'raid_3': '三號測試',
                                     'raid_4': '四號測試'}):
            self.assertEqual(g.assist_raid_name(2), '二號測試')
            self.assertEqual(g.assist_raid_name(3), '三號測試')
            self.assertEqual(g.assist_raid_name(4), '四號測試')
            for n in (2, 3, 4):
                g.ASSIST_PRESET = n
                g.list_cards()
                self.assertIn(g.assist_raid_name(n), g.TAB.expressions[-1])

    def test_session_options_accept_only_1_2_3_4(self):
        for n in (1, 2, 3, 4):
            self.assertEqual(g.session_options({'assist_preset': n})['assist_preset'], n)
            self.assertEqual(g.session_options({'assist_preset': str(n)})['assist_preset'], n)
        for bad in (0, 5, -1, 'x', None):
            self.assertEqual(g.session_options({'assist_preset': bad})['assist_preset'], 1)
        self.assertEqual(g.session_options({})['assist_preset'], 1)

    def test_list_cards_can_skip_the_name_filter(self):
        g.TAB = FakeTab(cards=[{'i': 0, 'name': '別のボス', 'count': 6, 'hp': 0.0,
                                'time': '00:10:00', 'request': '', 'top': 0, 'bottom': 100}])
        cards = g.list_cards(match_name=False)
        self.assertEqual(cards[0]['name'], '別のボス')
        expr = g.TAB.expressions[-1]
        self.assertIn('const MATCH_NAME = false', expr)
        self.assertIn('if (MATCH_NAME && RAID', expr)
        g.list_cards()
        self.assertIn('const MATCH_NAME = true', g.TAB.expressions[-1])

    def test_fingerprint_ignores_position_but_detects_a_changed_request(self):
        old = [{'i': 0, 'name': 'A', 'count': 1, 'hp': 90.0,
                'time': '00:10:00', 'request': 'old', 'top': 0, 'bottom': 100}]
        scrolled = [dict(old[0], top=500, bottom=600)]
        changed = [dict(old[0], request='new')]
        self.assertEqual(g.list_fingerprint(old), g.list_fingerprint(scrolled))
        self.assertNotEqual(g.list_fingerprint(old), g.list_fingerprint(changed))

    def test_fast_wait_returns_first_new_card_regardless_of_name_hp_count(self):
        old = [{'i': 0, 'name': '舊本', 'count': 1, 'hp': 99.0,
                'time': '00:10:00', 'request': 'old', 'top': 0, 'bottom': 100}]
        first_new = {'i': 2, 'name': '完全不同的名字', 'count': 6, 'hp': None,
                     'time': '00:05:00', 'request': 'first', 'top': 200, 'bottom': 300}
        second_new = {'i': 3, 'name': '第二個', 'count': 1, 'hp': 100.0,
                      'time': '00:05:00', 'request': 'second', 'top': 300, 'bottom': 400}
        replies = [old, old, [first_new, second_new]]
        seen = []

        def fake_cards(match_name=True):
            seen.append(match_name)
            return replies.pop(0)

        with mock.patch.object(g, 'list_cards', side_effect=fake_cards), \
             mock.patch.object(g, 'battle_state', return_value={}), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'check_stop'):
            state, cand = g.wait_fresh_candidate(g.list_fingerprint(old))
        self.assertEqual(state, 'candidate')
        self.assertEqual(cand['i'], 2)       # 第一張，沒有依 HP／人數／名稱排序或排除
        self.assertEqual(seen, [False, False, False])

    def test_fast_wait_times_out_when_the_list_never_changes(self):
        old = [{'i': 0, 'name': '舊本', 'count': 1, 'hp': 99.0,
                'time': '00:10:00', 'request': 'old', 'top': 0, 'bottom': 100}]
        clock = {'t': 0.0}

        def tick():
            clock['t'] += 0.5
            return clock['t']

        with mock.patch.object(g, 'list_cards', return_value=old), \
             mock.patch.object(g, 'battle_state', return_value={}), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g.time, 'time', side_effect=tick):
            state, cand = g.wait_fresh_candidate(g.list_fingerprint(old), timeout=1.0)
        self.assertEqual(state, 'timeout')
        self.assertIsNone(cand)

    def test_ensure_preset_skips_a_click_when_target_is_already_active(self):
        with mock.patch.object(g, 'preset_state',
                               return_value={'found': True, 'active': True,
                                             'supported': True}), \
             mock.patch.object(g, 'click_sel') as click:
            self.assertEqual(g.ensure_assist_preset(2), 'active')
        click.assert_not_called()

    def test_ensure_preset_clicks_then_waits_for_active_marker(self):
        states = [
            {'found': True, 'active': False, 'supported': True},
            {'found': True, 'active': False, 'supported': True},
            {'found': True, 'active': True, 'supported': True},
        ]
        with mock.patch.object(g, 'preset_state', side_effect=states), \
             mock.patch.object(g, 'click_sel', return_value=True) as click, \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'check_stop'):
            self.assertEqual(g.ensure_assist_preset(3), 'switched')
        click.assert_called_once_with('.btn-search-switch.slot3')

    def test_ensure_preset_falls_back_when_no_active_marker_is_available(self):
        state = {'found': True, 'active': False, 'supported': False}
        with mock.patch.object(g, 'preset_state', return_value=state), \
             mock.patch.object(g, 'click_sel', return_value=True) as click, \
             mock.patch.object(g, 'sleep_i', return_value=True) as sleep, \
             mock.patch.object(g, 'log'):
            self.assertEqual(g.ensure_assist_preset(1), 'switched')
        click.assert_called_once_with('.btn-search-switch.slot1')
        self.assertTrue(0.45 <= sleep.call_args.args[0] <= 0.75)

    def test_ensure_preset_handles_missing_button_and_unconfirmed_state(self):
        with mock.patch.object(g, 'preset_state', return_value={'found': False}), \
             mock.patch.object(g, 'click_sel') as click:
            self.assertEqual(g.ensure_assist_preset(1), 'missing')
        click.assert_not_called()

        states = [{'found': True, 'active': False, 'supported': True}] * 100
        with mock.patch.object(g, 'preset_state', side_effect=states), \
             mock.patch.object(g, 'click_sel', return_value=True), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'check_stop'):
            self.assertEqual(g.ensure_assist_preset(1, timeout=0.2), 'unconfirmed')

    def test_run_preset1_uses_fast_path_and_does_not_full_scan(self):
        g.ASSIST_PRESET = 1
        g.TAB = FakeTab()
        g.STOPPED = False
        cand = {'i': 7, 'name': '不看名字', 'count': 6, 'hp': None,
                'time': '00:01:00', 'request': 'first', 'top': 200, 'bottom': 300}
        old_cards = [{'i': 0, 'name': '舊的', 'count': 2, 'hp': 80.0,
                      'time': '00:02:00', 'request': 'old', 'top': 0, 'bottom': 100}]
        list_calls = []

        def fake_cards(match_name=True):
            list_calls.append(match_name)
            return list(old_cards)

        with mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'scroll_top'), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'read_text', return_value=LIST_TXT), \
             mock.patch.object(g, 'ensure_assist_preset', return_value='active'), \
             mock.patch.object(g, 'list_cards', side_effect=fake_cards), \
             mock.patch.object(g, 'click_sel', return_value=True) as click, \
             mock.patch.object(g, 'wait_fresh_candidate',
                               return_value=('candidate', cand)) as fast_wait, \
             mock.patch.object(g, 'click_card', side_effect=g.StopRequested('測試')) as click_card, \
             mock.patch.object(g, 'find_candidate_on_list') as full_scan, \
             mock.patch.object(g, 'log'):
            g.run(dry=False)
        full_scan.assert_not_called()
        self.assertEqual(list_calls, [False])
        fast_wait.assert_called_once_with(g.list_fingerprint(old_cards))
        click.assert_called_with(g.CFG['refresh_sel'])
        click_card.assert_called_once_with(7)

    def test_run_preset2_3_4_keep_the_old_scan_path(self):
        for n in (2, 3, 4):
            with self.subTest(preset=n):
                g.ASSIST_PRESET = n
                g.TAB = FakeTab()
                g.STOPPED = False
                cand = {'i': 4, 'name': g.CFG['raid_%d' % n], 'count': 1, 'hp': 95.0,
                        'time': '00:02:00', 'request': 'old-rule', 'top': 100, 'bottom': 200}
                with mock.patch.object(g, 'is_gbf_page', return_value=True), \
                     mock.patch.object(g, 'scroll_top'), \
                     mock.patch.object(g, 'sleep_i', return_value=True), \
                     mock.patch.object(g, 'read_text',
                                       side_effect=[LIST_TXT, LIST_TXT + '新しいカード\n']), \
                     mock.patch.object(g, 'ensure_assist_preset', return_value='active'), \
                     mock.patch.object(g, 'click_sel', return_value=True), \
                     mock.patch.object(g, 'wait_fresh_candidate') as fast_wait, \
                     mock.patch.object(g, 'find_candidate_on_list',
                                       return_value=cand) as full_scan, \
                     mock.patch.object(g, 'click_card',
                                       side_effect=g.StopRequested('測試')), \
                     mock.patch.object(g, 'log'):
                    g.run(dry=False)
                fast_wait.assert_not_called()
                full_scan.assert_called_once_with()


# ===================== 單次流程：進場 → FULL AUTO → 撤退 =====================
class OneCycleTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB
        self._wait_page = mock.patch.object(g, '_wait_for_gbf_page', return_value=True)
        self._wait_page.start()

    def tearDown(self):
        self._wait_page.stop()
        g.TAB = self._tab

    def test_wait_for_gbf_page_retries_the_initial_blank_target(self):
        snapshots = [('', ''),
                     ('https://game.granbluefantasy.jp/', 'グランブルーファンタジー')]
        times = iter([0.0, 0.0, 1.0])
        with mock.patch.object(g, 'page_info', side_effect=lambda: snapshots.pop(0)), \
             mock.patch.object(g.time, 'time', side_effect=lambda: next(times)), \
             mock.patch.object(g, 'sleep_i'), \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'log'):
            self.assertTrue(g._wait_for_gbf_page(timeout=30.0))

    def test_default_target_is_the_requested_supporter_url(self):
        self.assertEqual(
            g.ONE_CYCLE_URL,
            'https://game.granbluefantasy.jp/#quest/supporter/104061/3')

    def test_target_url_validation_and_supporter_ok_selector_derivation(self):
        custom = 'https://game.granbluefantasy.jp/#quest/supporter/123456/2/'
        self.assertEqual(g.normalize_one_cycle_url(g.ONE_CYCLE_URL), g.ONE_CYCLE_URL)
        self.assertEqual(g.normalize_one_cycle_url(custom),
                         'https://game.granbluefantasy.jp/#quest/supporter/123456/2')
        self.assertEqual(g.one_cycle_supporter_ok_selector(custom),
                         '.btn-usual-ok[data-quest-id="123456"][data-type-id="2"]')
        for bad in (
                'http://game.granbluefantasy.jp/#quest/supporter/1/2',
                'https://evil.example/#quest/supporter/1/2',
                'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                'https://game.granbluefantasy.jp/#quest/supporter/abc/3',
                'https://game.granbluefantasy.jp/#quest/supporter/1/2?x=1',
                'https://game.granbluefantasy.jp/#quest/supporter/1/2/3',
                'javascript:alert(1)'):
            self.assertIsNone(g.normalize_one_cycle_url(bad), repr(bad))

    def test_invalid_target_url_is_rejected_before_any_io(self):
        with mock.patch.object(g, '_battle_state_raw') as probe, \
             mock.patch.object(g, 'cdp_call') as nav, \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle(url='https://game.granbluefantasy.jp/#quest/index/0/0/1')
        self.assertIn('網址格式不允許', reason)
        probe.assert_not_called()
        nav.assert_not_called()

    def test_refuses_to_navigate_away_from_an_active_battle(self):
        with mock.patch.object(g, '_battle_state_raw',
                               return_value={'url': 'https://game.granbluefantasy.jp/#raid/1',
                                             'ready': True}), \
             mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'cdp_call') as nav, \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle()
        self.assertIn('不是安全', reason)
        nav.assert_not_called()

    def test_refuses_when_initial_probe_fails_or_page_is_not_safe(self):
        with mock.patch.object(g, '_battle_state_raw', side_effect=RuntimeError('boom')), \
             mock.patch.object(g, 'cdp_call') as nav, \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle()
        self.assertIn('讀不到目前畫面', reason)
        nav.assert_not_called()

        with mock.patch.object(g, '_battle_state_raw', return_value={
                'url': 'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                'ready': False, 'dialog': True, 'turn': None}), \
             mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'cdp_call') as nav, \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle()
        self.assertIn('不是安全', reason)
        nav.assert_not_called()

    def test_supporter_ok_and_full_have_no_coordinate_fallback(self):
        with mock.patch.object(g, 'click_sel', return_value=False) as click_sel, \
             mock.patch.object(g, 'click_viewport') as click_vp, \
             mock.patch.object(g, 'log'):
            self.assertFalse(g.click_one_cycle_supporter_ok())
        click_sel.assert_called_once_with(g.ONE_CYCLE_SUPPORTER_OK_SEL, jit=2)
        click_vp.assert_not_called()

        with mock.patch.object(g, 'battle_state', return_value={
                'url': 'https://game.granbluefantasy.jp/#raid/1',
                'ready': True, 'turn': '1'}), \
             mock.patch.object(g, 'click_sel', return_value=False) as click_sel, \
             mock.patch.object(g, 'click_viewport') as click_vp, \
             mock.patch.object(g, 'log'):
            self.assertFalse(g.click_one_cycle_full())
        click_sel.assert_called_once_with(g.CFG['full_attack_sel'], jit=2)
        click_vp.assert_not_called()

    def test_retreat_confirm_js_requires_a_real_withdraw_popup(self):
        self.assertIn('.pop-usual', g.RETREAT_CONFIRM_POINT_JS)
        self.assertIn('撤退確認', g.RETREAT_CONFIRM_POINT_JS)
        self.assertIn('pop-result-withdraw', g.RETREAT_CONFIRM_POINT_JS)
        self.assertIn("querySelector('.btn-usual-ok')", g.RETREAT_CONFIRM_POINT_JS)
        self.assertIn('querySelectorAll(__SEL__)', g.RAID_MENU_POINT_JS)
        self.assertNotIn('__visible(pop)', g.RETREAT_MENU_POINT_JS)
        self.assertNotIn('__visible(box)', g.RETREAT_CONFIRM_POINT_JS)

    def _safe_page_patches(self, **over):
        values = {
            'cdp_call': mock.patch.object(g, 'cdp_call', return_value={}),
            'page_url': mock.patch.object(g, 'page_url', return_value='about:blank'),
            'is_gbf_page': mock.patch.object(g, 'is_gbf_page', return_value=True),
            '_battle_state_raw': mock.patch.object(
                g, '_battle_state_raw',
                return_value={'url': 'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                              'ready': False, 'dialog': False, 'turn': None}),
            'sleep_i': mock.patch.object(g, 'sleep_i', return_value=True),
            'check_stop': mock.patch.object(g, 'check_stop'),
            'log': mock.patch.object(g, 'log'),
            'note': mock.patch.object(g, 'note'),
            '_wait_one_cycle_turn2': mock.patch.object(
                g, '_wait_one_cycle_turn2', return_value=True),
            '_reload_one_cycle_turn2': mock.patch.object(
                g, '_reload_one_cycle_turn2',
                return_value={'turn': '2', 'ready': True,
                              'url': 'https://game.granbluefantasy.jp/#raid/1'}),
            '_open_one_cycle_result_once': mock.patch.object(
                g, '_open_one_cycle_result_once', return_value=True),
        }
        values.update(over)
        return values

    def test_happy_path_clicks_only_after_each_screen_is_confirmed(self):
        order = []

        def nav(method, params=None, timeout=None):
            if method == 'Page.navigate':
                order.append('nav:' + params['url'])
            return {}

        def ok(*a):
            order.append('OK')
            return True

        def full():
            order.append('FULL')
            return True

        def turn2():
            order.append('TURN2')
            return True

        def reload2(timeout=45.0):
            order.append('RELOAD2')
            return {'turn': '2', 'ready': True,
                    'url': 'https://game.granbluefantasy.jp/#raid/1'}

        def retreat():
            order.append('撤退')
            return True

        def confirm(*a, **kw):
            order.append('確認OK')
            return True

        def next_result(timeout=20.0):
            order.append('NEXT')
            return 'https://game.granbluefantasy.jp/#result/empty/1'

        p = self._safe_page_patches(
            cdp_call=mock.patch.object(g, 'cdp_call', side_effect=nav),
            _wait_one_cycle_supporter=mock.patch.object(
                g, '_wait_one_cycle_supporter', return_value='サポーター\nOK'),
            click_one_cycle_supporter_ok=mock.patch.object(
                g, 'click_one_cycle_supporter_ok', side_effect=ok),
            _wait_one_cycle_battle=mock.patch.object(
                g, '_wait_one_cycle_battle', return_value={'turn': '1', 'ready': True}),
            click_one_cycle_full=mock.patch.object(
                g, 'click_one_cycle_full', side_effect=full),
            _wait_one_cycle_turn2=mock.patch.object(
                g, '_wait_one_cycle_turn2', side_effect=turn2),
            _reload_one_cycle_turn2=mock.patch.object(
                g, '_reload_one_cycle_turn2', side_effect=reload2),
            _open_raid_menu_and_click_retreat=mock.patch.object(
                g, '_open_raid_menu_and_click_retreat', side_effect=retreat),
            _wait_retreat_confirm_or_left=mock.patch.object(
                g, '_wait_retreat_confirm_or_left',
                return_value=('confirm', {'x': 10, 'y': 20})),
            _wait_left_battle=mock.patch.object(g, '_wait_left_battle', return_value=True),
            _click_retire_next_and_wait_result=mock.patch.object(
                g, '_click_retire_next_and_wait_result', side_effect=next_result),
            click_viewport=mock.patch.object(g, 'click_viewport', side_effect=confirm),
        )
        started = []
        started_mocks = {}
        for name in ('cdp_call', 'page_url', 'is_gbf_page', '_battle_state_raw',
                     'sleep_i', 'check_stop', 'log', 'note',
                     '_wait_one_cycle_supporter', 'click_one_cycle_supporter_ok',
                     '_wait_one_cycle_battle', 'click_one_cycle_full',
                     '_wait_one_cycle_turn2', '_reload_one_cycle_turn2',
                     '_open_raid_menu_and_click_retreat',
                     '_wait_retreat_confirm_or_left', '_wait_left_battle',
                     '_click_retire_next_and_wait_result',
                     'click_viewport'):
            started_mocks[name] = p[name].start()
            started.append(p[name])
        try:
            reason = g.run_one_cycle()
        finally:
            for patcher in reversed(started):
                patcher.stop()

        self.assertEqual(order, ['nav:about:blank', 'nav:' + g.ONE_CYCLE_URL,
                                 'OK', 'FULL', 'TURN2', 'RELOAD2', '撤退', '確認OK',
                                 'NEXT'])
        started_mocks['click_viewport'].assert_called_once_with(
            10, 20, jit=2, label='retreat confirm OK')
        started_mocks['_click_retire_next_and_wait_result'].assert_called_once_with()
        self.assertEqual(reason, '單次流程完成：進場 → FULL AUTO → TURN 2 → 撤退 → Next')

    def test_retire_next_js_only_targets_the_result_button_inside_retire_box(self):
        self.assertIn("querySelectorAll('.prt-command-end.retire')",
                      g.RETIRE_NEXT_POINT_JS)
        self.assertIn("querySelector('.btn-result')", g.RETIRE_NEXT_POINT_JS)
        self.assertIn('__interactable(el)', g.RETIRE_NEXT_POINT_JS)
        self.assertNotIn('document.querySelectorAll(\'.btn-result\')',
                         g.RETIRE_NEXT_POINT_JS)
        self.assertIn('.prt-command-end.retire', g.RETIRE_DONE_JS)

    def test_retire_next_clicks_once_and_waits_for_result_page(self):
        points = iter([None, {'x': 100, 'y': 200}])
        states = [
            {'url': 'https://game.granbluefantasy.jp/#raid/1'},
            {'url': 'https://game.granbluefantasy.jp/#raid/1'},
            {'url': 'https://game.granbluefantasy.jp/#result/empty/1'},
        ]
        with mock.patch.object(g, 'battle_state', side_effect=states), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'retire_next_point', side_effect=lambda: next(points)), \
             mock.patch.object(g, 'click_viewport', return_value=True) as click, \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'log'):
            url = g._click_retire_next_and_wait_result(timeout=5.0)
        self.assertEqual(url, 'https://game.granbluefantasy.jp/#result/empty/1')
        click.assert_called_once_with(100, 200, jit=2, label='retire Next')

    def test_retire_next_timeout_without_button_never_opens_menu_or_result(self):
        with mock.patch.object(g, 'battle_state', return_value={
                'url': 'https://game.granbluefantasy.jp/#raid/1'}), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'retire_next_point', return_value=None), \
             mock.patch.object(g, 'click_viewport') as click, \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'log'):
            self.assertIsNone(g._click_retire_next_and_wait_result(timeout=0.0))
        click.assert_not_called()

    def test_retire_next_is_not_clicked_twice_when_result_page_never_appears(self):
        with mock.patch.object(g, 'battle_state', return_value={
                'url': 'https://game.granbluefantasy.jp/#raid/1'}), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'retire_next_point',
                               return_value={'x': 3, 'y': 4}), \
             mock.patch.object(g, 'click_viewport', return_value=True) as click, \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'log', return_value=None):
            self.assertIsNone(g._click_retire_next_and_wait_result(timeout=0.0))
        click.assert_called_once_with(3, 4, jit=2, label='retire Next')

    def test_retire_next_skips_click_when_already_on_result_page(self):
        url = 'https://game.granbluefantasy.jp/#result/empty/1'
        with mock.patch.object(g, 'battle_state', return_value={'url': url}), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'retire_next_point') as point, \
             mock.patch.object(g, 'click_viewport') as click, \
             mock.patch.object(g, 'log'):
            self.assertEqual(g._click_retire_next_and_wait_result(timeout=0.0), url)
        point.assert_not_called()
        click.assert_not_called()

    def test_retire_next_failure_aborts_the_round_without_success(self):
        with mock.patch.object(g, 'page_url', return_value='https://game.granbluefantasy.jp/#raid/1'), \
             mock.patch.object(g, '_click_retire_next_and_wait_result', return_value=None), \
             mock.patch.object(g, 'log'):
            reason = g._finish_one_cycle_after_retreat()
        self.assertTrue(reason.startswith('單次流程中止'))
        self.assertIn('Next', reason)

    def test_no_clicks_when_supporter_screen_never_appears(self):
        p = self._safe_page_patches(
            _wait_one_cycle_supporter=mock.patch.object(
                g, '_wait_one_cycle_supporter', return_value=None),
            click_one_cycle_supporter_ok=mock.patch.object(
                g, 'click_one_cycle_supporter_ok'),
        )
        started = []
        started_mocks = {}
        for name in ('cdp_call', 'page_url', 'is_gbf_page', '_battle_state_raw',
                     'sleep_i', 'check_stop', 'log', 'note',
                     '_wait_one_cycle_supporter', 'click_one_cycle_supporter_ok',
                     '_wait_one_cycle_turn2', '_reload_one_cycle_turn2'):
            started_mocks[name] = p[name].start()
            started.append(p[name])
        try:
            reason = g.run_one_cycle()
        finally:
            for patcher in reversed(started):
                patcher.stop()
        started_mocks['click_one_cycle_supporter_ok'].assert_not_called()
        self.assertIn('等不到サポーター畫面', reason)

    def test_no_full_or_retreat_when_battle_screen_never_becomes_ready(self):
        p = self._safe_page_patches(
            _wait_one_cycle_supporter=mock.patch.object(
                g, '_wait_one_cycle_supporter', return_value='サポーター'),
            click_one_cycle_supporter_ok=mock.patch.object(
                g, 'click_one_cycle_supporter_ok', return_value=True),
            _wait_one_cycle_battle=mock.patch.object(
                g, '_wait_one_cycle_battle', return_value=None),
            click_one_cycle_full=mock.patch.object(g, 'click_one_cycle_full'),
            _open_raid_menu_and_click_retreat=mock.patch.object(
                g, '_open_raid_menu_and_click_retreat'),
        )
        started = []
        started_mocks = {}
        for name in ('cdp_call', 'page_url', 'is_gbf_page', '_battle_state_raw',
                     'sleep_i', 'check_stop', 'log', 'note',
                     '_wait_one_cycle_supporter', 'click_one_cycle_supporter_ok',
                     '_wait_one_cycle_battle', 'click_one_cycle_full',
                     '_wait_one_cycle_turn2', '_reload_one_cycle_turn2',
                     '_open_raid_menu_and_click_retreat'):
            started_mocks[name] = p[name].start()
            started.append(p[name])
        try:
            reason = g.run_one_cycle()
        finally:
            for patcher in reversed(started):
                patcher.stop()
        started_mocks['click_one_cycle_full'].assert_not_called()
        started_mocks['_open_raid_menu_and_click_retreat'].assert_not_called()
        self.assertIn('等不到戰鬥畫面', reason)

    def test_no_menu_or_retreat_when_full_button_is_missing(self):
        p = self._safe_page_patches(
            _wait_one_cycle_supporter=mock.patch.object(
                g, '_wait_one_cycle_supporter', return_value='サポーター'),
            click_one_cycle_supporter_ok=mock.patch.object(
                g, 'click_one_cycle_supporter_ok', return_value=True),
            _wait_one_cycle_battle=mock.patch.object(
                g, '_wait_one_cycle_battle', return_value={'turn': '1', 'ready': True}),
            click_one_cycle_full=mock.patch.object(
                g, 'click_one_cycle_full', return_value=False),
            _open_raid_menu_and_click_retreat=mock.patch.object(
                g, '_open_raid_menu_and_click_retreat'),
        )
        started = []
        started_mocks = {}
        for name in ('cdp_call', 'page_url', 'is_gbf_page', '_battle_state_raw',
                     'sleep_i', 'check_stop', 'log', 'note',
                     '_wait_one_cycle_supporter', 'click_one_cycle_supporter_ok',
                     '_wait_one_cycle_battle', 'click_one_cycle_full',
                     '_wait_one_cycle_turn2', '_reload_one_cycle_turn2',
                     '_open_raid_menu_and_click_retreat'):
            started_mocks[name] = p[name].start()
            started.append(p[name])
        try:
            reason = g.run_one_cycle()
        finally:
            for patcher in reversed(started):
                patcher.stop()
        started_mocks['_open_raid_menu_and_click_retreat'].assert_not_called()
        self.assertIn('找不到 FULL 按鈕', reason)

    def test_never_clicks_ok_when_retreat_confirmation_is_not_recognised(self):
        p = self._safe_page_patches(
            _wait_one_cycle_supporter=mock.patch.object(
                g, '_wait_one_cycle_supporter', return_value='サポーター'),
            click_one_cycle_supporter_ok=mock.patch.object(
                g, 'click_one_cycle_supporter_ok', return_value=True),
            _wait_one_cycle_battle=mock.patch.object(
                g, '_wait_one_cycle_battle', return_value={'turn': '1', 'ready': True}),
            click_one_cycle_full=mock.patch.object(
                g, 'click_one_cycle_full', return_value=True),
            _open_raid_menu_and_click_retreat=mock.patch.object(
                g, '_open_raid_menu_and_click_retreat', return_value=True),
            _wait_retreat_confirm_or_left=mock.patch.object(
                g, '_wait_retreat_confirm_or_left', return_value=('timeout', None)),
            click_viewport=mock.patch.object(g, 'click_viewport'),
        )
        started = []
        started_mocks = {}
        for name in ('cdp_call', 'page_url', 'is_gbf_page', '_battle_state_raw',
                     'sleep_i', 'check_stop', 'log', 'note',
                     '_wait_one_cycle_supporter', 'click_one_cycle_supporter_ok',
                     '_wait_one_cycle_battle', 'click_one_cycle_full',
                     '_wait_one_cycle_turn2', '_reload_one_cycle_turn2',
                     '_open_raid_menu_and_click_retreat', '_wait_retreat_confirm_or_left',
                     'click_viewport'):
            started_mocks[name] = p[name].start()
            started.append(p[name])
        try:
            reason = g.run_one_cycle()
        finally:
            for patcher in reversed(started):
                patcher.stop()
        started_mocks['click_viewport'].assert_not_called()
        self.assertIn('撤退確認視窗', reason)

    def test_wait_turn2_accepts_turn2_after_waiting_on_turn1(self):
        states = [
            {'url': 'https://game.granbluefantasy.jp/#raid/1', 'ready': True,
             'turn': '1', 'dialog': False, 'result': False},
            {'url': 'https://game.granbluefantasy.jp/#raid/1', 'ready': True,
             'turn': '1', 'dialog': False, 'result': False},
            {'url': 'https://game.granbluefantasy.jp/#raid/1', 'ready': True,
             'turn': '2', 'dialog': False, 'result': False},
        ]
        with mock.patch.object(g, 'battle_state', side_effect=states), \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'check_stop'), mock.patch.object(g, 'log'):
            self.assertTrue(g._wait_one_cycle_turn2(timeout=5.0))

    def test_wait_turn2_returns_false_if_battle_ends_before_turn2(self):
        for state in (
                {'url': 'https://game.granbluefantasy.jp/#result_multi/1',
                 'turn': '1', 'result': True, 'dialog': False},
                {'url': 'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                 'turn': '1', 'result': False, 'dialog': False}):
            with mock.patch.object(g, 'battle_state', return_value=state), \
                 mock.patch.object(g, 'sleep_i', return_value=True), \
                 mock.patch.object(g, 'check_stop'), mock.patch.object(g, 'log'):
                self.assertFalse(g._wait_one_cycle_turn2(timeout=1.0))

    def test_reload_turn2_reloads_before_waiting_for_ready_turn2(self):
        order = []

        def ready(timeout, honor_safe_stop=True):
            order.append(('ready', timeout, honor_safe_stop))
            return {'url': 'https://game.granbluefantasy.jp/#raid/1',
                    'turn': '2', 'ready': True}

        with mock.patch.object(g, 'document_token', return_value=123), \
             mock.patch.object(g, 'reload',
                               side_effect=lambda tag='reload': order.append(('reload', tag)) or True), \
             mock.patch.object(g, 'wait_new_document',
                               side_effect=lambda before, timeout: order.append(('newdoc', before)) or True), \
             mock.patch.object(g, 'wait_battle_ready', side_effect=ready), \
             mock.patch.object(g, 'check_stop'), mock.patch.object(g, 'log'):
            st = g._reload_one_cycle_turn2(12.0)
        self.assertEqual(st['turn'], '2')
        self.assertEqual(order[0][0], 'reload')
        self.assertEqual(order[1], ('newdoc', 123))
        self.assertEqual(order[2][0], 'ready')
        self.assertIs(order[2][2], False)      # 安全停止要讓這一輪做完，不因停止旗標不補等

    def test_result_link_opens_once_for_each_retry(self):
        self.assertEqual(g.ONE_CYCLE_RESULT_URL,
                         'https://game.granbluefantasy.jp/#result/empty/2093624658')
        urls = iter(['https://game.granbluefantasy.jp/#raid/1',
                     g.ONE_CYCLE_RESULT_URL, g.ONE_CYCLE_RESULT_URL])

        def page_url():
            return next(urls, g.ONE_CYCLE_RESULT_URL)

        with mock.patch.object(g, 'cdp_call') as nav, \
             mock.patch.object(g, 'note'), \
             mock.patch.object(g, 'page_url', side_effect=page_url), \
             mock.patch.object(g, 'document_token', return_value=7), \
             mock.patch.object(g, 'reload') as reload_, \
             mock.patch.object(g, 'sleep_i', return_value=True), \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'battle_state',
                               return_value={'url': g.ONE_CYCLE_RESULT_URL}), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'read_text', return_value=''), \
             mock.patch.object(g, 'log'):
            self.assertTrue(g._open_one_cycle_result_once(timeout=2.0))
        nav.assert_called_once_with('Page.navigate',
                                    {'url': g.ONE_CYCLE_RESULT_URL}, timeout=30)
        reload_.assert_not_called()

    def test_loop_runs_until_safe_stop_after_completed_round(self):
        rounds = {'n': 0}

        def fake_round(target):
            rounds['n'] += 1
            return '單次流程完成：進場 → FULL AUTO → TURN 2 → 撤退'

        with mock.patch.object(g, '_run_one_cycle_round', side_effect=fake_round) as run_round, \
             mock.patch.object(g, '_open_one_cycle_result_once', return_value=True) as open_result, \
             mock.patch.object(g, '_battle_state_raw', return_value={
                 'url': 'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                 'ready': False, 'result': False, 'dialog': False, 'turn': None}), \
             mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'stop_requested', side_effect=lambda: rounds['n'] >= 2), \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle(loop=True)
        self.assertEqual(run_round.call_count, 2)
        # 每一輪已由 Next 到結果畫面；成功的輪與輪之間不再自己開舊的結果連結。
        open_result.assert_not_called()
        self.assertEqual(rounds['n'], 2)
        self.assertIn('單次流程完成', reason)

    def test_loop_reopens_result_until_entry_is_triggered(self):
        calls = {'rounds': 0, 'done': 0}

        def fake_round(target):
            calls['rounds'] += 1
            if calls['rounds'] == 2:
                return '單次流程中止：等不到戰鬥畫面'
            calls['done'] += 1
            return '單次流程完成：進場 → FULL AUTO → TURN 2 → 撤退'

        with mock.patch.object(g, '_run_one_cycle_round', side_effect=fake_round) as run_round, \
             mock.patch.object(g, '_open_one_cycle_result_once', return_value=True) as open_result, \
             mock.patch.object(g, '_battle_state_raw', return_value={
                 'url': 'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                 'ready': False, 'result': False, 'dialog': False, 'turn': None}), \
             mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'stop_requested', side_effect=lambda: calls['done'] >= 2), \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle(loop=True)
        self.assertEqual(run_round.call_count, 3)
        # 只有「進場尚未觸發」那一次需要開結果連結重設，之後才重試。
        self.assertEqual(open_result.call_count, 1)
        self.assertEqual(calls['done'], 2)
        self.assertIn('單次流程完成', reason)

    def test_loop_stops_on_first_aborted_round(self):
        with mock.patch.object(g, '_run_one_cycle_round',
                               return_value='單次流程中止：未到 TURN 2') as run_round, \
             mock.patch.object(g, '_open_one_cycle_result_once') as open_result, \
             mock.patch.object(g, '_battle_state_raw', return_value={
                 'url': 'https://game.granbluefantasy.jp/#quest/index/0/0/1',
                 'ready': False, 'result': False, 'dialog': False, 'turn': None}), \
             mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'check_challenge'), \
             mock.patch.object(g, 'check_stop'), \
             mock.patch.object(g, 'stop_requested', return_value=False), \
             mock.patch.object(g, 'log'):
            reason = g.run_one_cycle(loop=True)
        run_round.assert_called_once_with(g.ONE_CYCLE_URL)
        open_result.assert_not_called()
        self.assertIn('中止', reason)

    def test_one_cycle_session_option_is_boolean(self):
        self.assertIs(g.session_options({'one_cycle': 1})['one_cycle'], True)
        self.assertIs(g.session_options({})['one_cycle'], False)
        self.assertIs(g.session_options({'one_cycle_loop': 1})['one_cycle_loop'], True)
        self.assertIs(g.session_options({})['one_cycle_loop'], False)
        custom = 'https://game.granbluefantasy.jp/#quest/supporter/123456/2'
        self.assertEqual(g.session_options({'one_cycle_url': custom + '/'})['one_cycle_url'],
                         custom)
        self.assertIsNone(g.session_options({'one_cycle_url': 'https://evil.example/x'})
                          ['one_cycle_url'])


# ===================== 驗證頁偵測（多條件，不只看文字） =====================
class ChallengeDetectionTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB

    def tearDown(self):
        g.TAB = self._tab

    def test_captcha_markers_cover_common_variants(self):
        for txt in ('Access Verification', 'Enter the verification below.',
                    'Just a moment...', 'Checking your browser before accessing',
                    'Verify you are human', 'hCaptcha', 'cf-challenge',
                    'ロボットではありません', '請完成驗證', '驗證碼'):
            self.assertTrue(g.captcha_present(txt), '應該要抓到：%r' % txt)
        self.assertFalse(g.captcha_present(LIST_TXT))
        self.assertFalse(g.captcha_present(''))
        self.assertFalse(g.captcha_present(None))

    def test_challenge_signals_from_url_iframe_and_dom(self):
        self.assertTrue(g.challenge_signals({'url': 'https://challenges.cloudflare.com/x'}))
        self.assertEqual(
            g.challenge_signals({'url': 'https://game.granbluefantasy.jp/#quest/assist'}), [])
        self.assertTrue(g.challenge_signals({'frames': ['', 'https://x/hcaptcha.js']}))
        self.assertTrue(g.challenge_signals({'marks': ['[class*=captcha]']}))

    def test_challenge_signals_tolerates_empty_state(self):
        self.assertEqual(g.challenge_signals(None), [])
        self.assertEqual(g.challenge_signals({}), [])

    def test_check_challenge_raises_on_signal_and_is_silent_otherwise(self):
        with self.assertRaises(g.CaptchaDetected):
            g.check_challenge({'url': 'https://www.recaptcha.net/recaptcha/api.js'})
        with self.assertRaises(g.CaptchaDetected):
            g.check_challenge({'marks': ['.g-recaptcha']})
        self.assertEqual(g.check_challenge({}), [])
        self.assertEqual(g.check_challenge(None), [])

    def test_probe_is_a_single_call_with_no_leftover_placeholders(self):
        tab = FakeTab(battle={'turn': '3', 'ready': True})
        g.TAB = tab
        state = g.battle_state()
        self.assertEqual(state.get('turn'), '3')
        self.assertEqual(len(tab.expressions), 1, '一次 battle_state 只能打一次 evaluate')
        expr = tab.expressions[0]
        for token in ('__MARK_SELS__', '__AUTO_SEL__', '__OK_SEL__'):
            self.assertNotIn(token, expr, 'placeholder 沒有被替換掉：%s' % token)
        self.assertIn('num-info', expr)

    def test_wait_battle_ready_stops_immediately_on_challenge(self):
        g.TAB = FakeTab(battle={'turn': '1', 'ready': False,
                                'url': 'https://challenges.cloudflare.com/turnstile'})
        with mock.patch.object(g.time, 'sleep'):
            with self.assertRaises(g.CaptchaDetected):
                g.wait_battle_ready(timeout=10)


# ===================== 安全停止 / 現場留存 =====================
class StopCaptureTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB
        self._here = g.HERE
        self._stopped = g.STOPPED
        self.tmp = tempfile.mkdtemp(prefix='gbf-stop-test-')
        g.HERE = self.tmp
        g.STOPPED = False
        g.TRAIL.clear()

    def tearDown(self):
        g.TAB = self._tab
        g.HERE = self._here
        g.STOPPED = self._stopped
        g.TRAIL.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _stop(self, kind='captcha', reason='測試原因'):
        img = Image.new('RGB', (8, 8))
        with mock.patch.object(g, 'screenshot', return_value=img), \
             mock.patch.object(g, 'page_url',
                               return_value='https://game.granbluefantasy.jp/#x'), \
             mock.patch.object(g, 'page_title', return_value='グランブルーファンタジー'), \
             mock.patch.object(g, 'viewport', return_value=(646, 972)), \
             mock.patch.object(g, 'log'), \
             mock.patch.object(g, '_notify') as notify:
            record = g.stop_and_capture(reason, kind=kind)
        return record, notify

    def test_stop_writes_screenshot_and_json_with_full_context(self):
        g.TAB = FakeTab()
        g.note('click', what='sel:.btn-search-refresh', x=502, y=297)
        record, notify = self._stop()

        self.assertTrue(g.STOPPED, '停止後 STOPPED 一定要是 True')
        self.assertEqual(record['kind'], 'captcha')
        self.assertEqual(record['reason'], '測試原因')
        self.assertEqual(record['url'], 'https://game.granbluefantasy.jp/#x')
        self.assertEqual(record['viewport'], [646, 972])
        self.assertIn('cooldown', record)
        self.assertTrue(any(a['a'] == 'click' for a in record['recent_actions']),
                        '最近動作摘要要含剛剛那個 click')
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'captcha_stop.png')))
        json_path = os.path.join(self.tmp, 'captcha_stop.json')
        self.assertTrue(os.path.isfile(json_path))
        with open(json_path, 'r', encoding='utf-8') as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk['reason'], '測試原因')
        self.assertTrue(on_disk['time'])
        notify.assert_called_once()

    def test_non_captcha_kinds_get_their_own_filenames(self):
        g.TAB = FakeTab()
        self._stop(kind='offpage', reason='被登出')
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'stop_offpage.json')))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'stop_offpage.png')))
        self.assertFalse(os.path.isfile(os.path.join(self.tmp, 'captcha_stop.json')))

    def test_stop_survives_dead_connection(self):
        """連截圖都失敗時，記錄還是要寫出來（不然就查不到原因了）。"""
        g.TAB = FakeTab()
        with mock.patch.object(g, 'screenshot', side_effect=RuntimeError('CDP 斷了')), \
             mock.patch.object(g, 'page_url', side_effect=RuntimeError('CDP 斷了')), \
             mock.patch.object(g, 'page_title', side_effect=RuntimeError('CDP 斷了')), \
             mock.patch.object(g, 'viewport', side_effect=RuntimeError('CDP 斷了')), \
             mock.patch.object(g, 'log'), mock.patch.object(g, '_notify'):
            record = g.stop_and_capture('連線掛了', kind='disconnect')
        self.assertIsNone(record['screenshot'])
        self.assertEqual(record['reason'], '連線掛了')
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'stop_disconnect.json')))

    def test_handle_captcha_stop_is_still_a_valid_entry_point(self):
        g.TAB = FakeTab()
        img = Image.new('RGB', (8, 8))
        with mock.patch.object(g, 'screenshot', return_value=img), \
             mock.patch.object(g, 'page_url', return_value='u'), \
             mock.patch.object(g, 'page_title', return_value='t'), \
             mock.patch.object(g, 'viewport', return_value=(1, 1)), \
             mock.patch.object(g, 'log'), mock.patch.object(g, '_notify'):
            record = g.handle_captcha_stop()
        self.assertEqual(record['kind'], 'captcha')


# ===================== 斷路器：不可逆失敗要停，不要無限重試 =====================
class CircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB
        self._stopped = g.STOPPED
        g.TAB = FakeTab()
        g.STOPPED = False

    def tearDown(self):
        g.TAB = self._tab
        g.STOPPED = self._stopped

    def test_run_gives_up_after_consecutive_errors(self):
        read = mock.Mock(side_effect=RuntimeError('boom'))
        with mock.patch.object(g, 'bind'), \
             mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'scroll_top'), \
             mock.patch.object(g, 'read_text', read), \
             mock.patch.object(g.time, 'sleep'), \
             mock.patch.object(g, 'log'), \
             mock.patch.object(g, 'stop_and_capture') as stop:
            g.run()
        self.assertEqual(stop.call_count, 1)
        self.assertEqual(stop.call_args.kwargs['kind'], 'error')
        self.assertEqual(read.call_count, g.CFG['max_consecutive_errors'])

    def test_run_gives_up_when_never_on_gbf_page(self):
        with mock.patch.object(g, 'bind'), \
             mock.patch.object(g, 'is_gbf_page', return_value=False), \
             mock.patch.object(g, 'battle_state', return_value={}), \
             mock.patch.object(g.time, 'sleep'), \
             mock.patch.object(g, 'log'), \
             mock.patch.object(g, 'stop_and_capture') as stop:
            g.run()
        self.assertEqual(stop.call_count, 1)
        self.assertEqual(stop.call_args.kwargs['kind'], 'offpage')

    def test_run_gives_up_after_repeated_rebind_failure(self):
        with mock.patch.object(g, 'is_gbf_page', return_value=True), \
             mock.patch.object(g, 'scroll_top'), \
             mock.patch.object(g, 'read_text', side_effect=g.TabLost('gone')), \
             mock.patch.object(g, 'bind', side_effect=RuntimeError('no chrome')), \
             mock.patch.object(g.time, 'sleep'), \
             mock.patch.object(g, 'log'), \
             mock.patch.object(g, 'stop_and_capture') as stop:
            g.run()
        self.assertEqual(stop.call_count, 1)
        self.assertEqual(stop.call_args.kwargs['kind'], 'disconnect')

    def test_run_returns_immediately_when_already_stopped(self):
        g.STOPPED = True
        with mock.patch.object(g, 'bind') as bind, \
             mock.patch.object(g, 'log'), \
             mock.patch.object(g, 'stop_and_capture') as stop:
            g.run()
        bind.assert_not_called()
        stop.assert_not_called()


# ===================== Chrome 生命週期 =====================
class ChromeLifecycleTests(unittest.TestCase):
    def setUp(self):
        cdp._LAUNCHED['proc'] = None

    def tearDown(self):
        cdp._LAUNCHED['proc'] = None

    def test_launch_binds_loopback_and_remembers_the_process(self):
        calls = {}

        class FakePopen(object):
            pid = 4242

            def __init__(self, args, **kw):
                calls['args'] = args

            def poll(self):
                return None

        real = cdp.subprocess.Popen
        cdp.subprocess.Popen = FakePopen
        try:
            proc = cdp.launch_chrome(45678, profile_dir=r'C:\tmp\p',
                                     chrome=r'C:\chrome.exe', url='https://x/')
        finally:
            cdp.subprocess.Popen = real
        self.assertIn('--remote-debugging-address=127.0.0.1', calls['args'])
        self.assertIs(proc, cdp._LAUNCHED['proc'])

    def test_never_launched_means_nothing_to_kill(self):
        self.assertFalse(cdp.kill_launched_chrome())

    def test_already_exited_process_is_not_killed(self):
        """單一實例交棒給既有 Chrome 時，我們 spawn 的 process 早就結束了。"""
        class Dead(object):
            pid = 1

            def poll(self):
                return 0

        cdp._LAUNCHED['proc'] = Dead()
        with mock.patch.object(cdp.subprocess, 'run') as run:
            self.assertFalse(cdp.kill_launched_chrome())
        run.assert_not_called()

    def test_own_process_tree_is_killed(self):
        class Alive(object):
            pid = 999

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        cdp._LAUNCHED['proc'] = Alive()
        with mock.patch.object(cdp.subprocess, 'run') as run:
            self.assertTrue(cdp.kill_launched_chrome())
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:3], ['taskkill', '/PID', '999'])
        self.assertIn('/T', cmd)
        self.assertIsNone(cdp._LAUNCHED['proc'], '殺過之後要清掉參照')


# ===================== 只點「真的點得到」的元素 =====================
class InteractableTargetTests(unittest.TestCase):
    """R1：點擊目標必須是可見、可互動、且中心點真的打得到它。

    這裡只驗「產生出來的 JS 長什麼樣」（本機沒有 JS runtime，行為驗證在
    tests/live_probe.py 用真 Chrome 做）。
    """

    TEMPLATES = (
        ('FIND_JS', lambda: g._js(g.FIND_JS, want='OK')),
        ('POINT_JS', lambda: g._js(g.POINT_JS, sel='.btn-auto')),
        ('CARDS_JS', lambda: g._js(g.CARDS_JS, raid='x', card_sel='div.btn-multi-raid',
                                   match_name=True)),
        ('CARD_POINT_JS', lambda: g._js(g.CARD_POINT_JS, card_sel='div.btn-multi-raid',
                                        gauge='.prt-raid-gauge', i=0)),
        ('UNCLAIMED_ITEM_JS', lambda: g._js(g.UNCLAIMED_ITEM_JS)),
    )

    def test_every_click_template_gets_the_helpers_inlined(self):
        for name, build in self.TEMPLATES:
            js = build()
            self.assertNotIn('__HELPERS__', js, '%s 的 helper 沒被插進去' % name)
            self.assertIn('__interactable', js, '%s 沒有用 __interactable' % name)
            self.assertIn('document.elementFromPoint', js, '%s 沒有 hit-test' % name)

    def test_no_placeholder_is_left_unsubstituted(self):
        for name, build in self.TEMPLATES:
            js = build()
            for token in re.findall(r'__[A-Z][A-Z0-9_]*__', js):
                self.fail('%s 還有沒被替換的 %s' % (name, token))

    def test_helper_checks_the_things_that_make_an_element_unclickable(self):
        js = g._js(g.POINT_JS, sel='x')
        for needle in ("getComputedStyle", "st.display === 'none'",
                       "st.visibility === 'hidden'", "st.pointerEvents === 'none'",
                       'opacity', "getAttribute('aria-hidden')", "hasAttribute('inert')",
                       'el.contains(hit)'):
            self.assertIn(needle, js, 'helper 少了這個檢查：%s' % needle)

    def test_card_scan_uses_style_check_only_not_hit_test(self):
        """候選卡片可能還在畫面外（要靠捲動才進得來），掃描階段不能做 hit-test。"""
        js = g._js(g.CARDS_JS, raid='x', card_sel='div.btn-multi-raid', match_name=True)
        self.assertIn('__visible(c)', js)
        self.assertNotIn('__interactable(c)', js)

    def test_click_helpers_actually_use_the_js_builder(self):
        """click_text / click_sel 要走 _js()，不然 __HELPERS__ 不會被換掉。"""
        tab = FakeTab(points={'data-buton-name': {'x': 410, 'y': 447}})
        g.TAB = tab
        try:
            g.click_data_name('救援依頼一覧へ')
        finally:
            g.TAB = self._tab
        for expr in tab.expressions:
            self.assertNotIn('__HELPERS__', expr)
            self.assertNotIn('__SEL__', expr)

    def setUp(self):
        self._tab = g.TAB

    def tearDown(self):
        g.TAB = self._tab


class FreshUserTests(unittest.TestCase):
    """全新下載的人會遇到的情況：沒有 chrome-profile、沒有書籤「本」、還沒登入。"""

    def setUp(self):
        self._tab = g.TAB
        self._list_url = g.LIST_URL
        self._cfg = dict(g.CFG)
        self._chrome = dict(gbf_runtime.RT.chrome)
        self._keep_chrome = g.KEEP_CHROME
        gbf_runtime.RT.clear_stop()
        gbf_runtime.RT.session_finish('測試重置', phase='idle')

    def tearDown(self):
        g.TAB = self._tab
        g.LIST_URL = self._list_url
        g.CFG.clear()
        g.CFG.update(self._cfg)
        g.KEEP_CHROME = self._keep_chrome
        # run_session() 會把 RT.chrome.port 設成 1；不還原的話會污染後面的 webui 測試
        gbf_runtime.RT.chrome.clear()
        gbf_runtime.RT.chrome.update(self._chrome)
        gbf_runtime.RT.clear_stop()
        gbf_runtime.RT.session_finish('測試結束', phase='idle')

    def _session(self, **over):
        """跑一次 run_session，把「一定會碰 Chrome」的部份全部換掉。"""
        opts = {'port': 1, 'no_cleanup': True, 'keep_chrome': True}
        opts.update(over)
        patches = [
            mock.patch.object(g, 'ensure_chrome', return_value=1),
            mock.patch.object(g, 'bind'),
            mock.patch.object(g, 'log'),
            mock.patch.object(g, 'page_title', return_value='グランブルーファンタジー'),
            mock.patch.object(g, 'page_url', return_value='https://game.granbluefantasy.jp/'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return g.run_session(opts)

    def test_fallback_list_url_is_configured_and_editable(self):
        self.assertTrue(g.CFG['fallback_list_url'])
        self.assertTrue(g.CFG['fallback_list_url'].startswith('https://game.granbluefantasy.jp/'))
        item = [i for i in gbf_config.SCHEMA if i['key'] == 'fallback_list_url']
        self.assertEqual(len(item), 1, 'fallback_list_url 應該要出現在 UI 的設定 schema 裡')
        self.assertEqual(item[0]['type'], 'str')

    def test_session_uses_fallback_when_no_bookmark_and_not_on_list(self):
        """沒有書籤、啟動時也不在列表頁 -> 用後備網址，而不是永遠回不去列表。"""
        with mock.patch.object(g, 'read_text', return_value='トップページ\nクエスト'), \
             mock.patch.object(g.cdp, 'find_bookmark_url', return_value=None), \
             mock.patch.object(g, 'run') as run:
            g.LIST_URL = None
            self._session()
        self.assertEqual(g.LIST_URL, g.CFG['fallback_list_url'])
        self.assertTrue(run.called, '還是要真的進到主流程')

    def test_session_prefers_the_current_page_over_the_fallback(self):
        """啟動時那一頁本來就是列表 -> 用那一頁，不要多繞一次。"""
        with mock.patch.object(g, 'read_text', return_value=LIST_TXT), \
             mock.patch.object(g.cdp, 'find_bookmark_url', return_value=None), \
             mock.patch.object(g, 'run'):
            g.LIST_URL = None
            self._session()
        self.assertNotEqual(g.LIST_URL, g.CFG['fallback_list_url'])
        self.assertIn('granbluefantasy', g.LIST_URL or '')

    def test_session_prefers_the_bookmark_over_the_fallback(self):
        with mock.patch.object(g, 'read_text', return_value='トップページ'), \
             mock.patch.object(g.cdp, 'find_bookmark_url',
                               return_value='https://game.granbluefantasy.jp/#quest/assist/bookmark'), \
             mock.patch.object(g, 'run'):
            g.LIST_URL = None
            self._session()
        self.assertIn('bookmark', g.LIST_URL or '')

    def test_empty_fallback_means_no_list_url(self):
        """使用者把後備網址清空 -> 維持舊行為（不要偷偷幫他決定）。"""
        g.CFG['fallback_list_url'] = ''
        with mock.patch.object(g, 'read_text', return_value='トップページ'), \
             mock.patch.object(g.cdp, 'find_bookmark_url', return_value=None), \
             mock.patch.object(g, 'run'):
            g.LIST_URL = None
            self._session()
        self.assertIsNone(g.LIST_URL)

    def test_one_cycle_session_skips_cleanup_and_normal_farming_loop(self):
        with mock.patch.object(g, 'run_one_cycle',
                               return_value='單次流程完成：進場 → FULL AUTO → 撤退') as one, \
             mock.patch.object(g, 'clear_unclaimed') as cleanup, \
             mock.patch.object(g, 'run') as normal_run:
            reason = self._session(one_cycle=True, one_cycle_loop=True)
        self.assertIn('單次流程完成', reason)
        one.assert_called_once_with(url=None, loop=True)
        cleanup.assert_not_called()
        normal_run.assert_not_called()

    def test_needs_login_becomes_a_clear_end_reason(self):
        """停在登入畫面 -> 結束原因要說「需要手動登入」，不是「正常結束」。"""
        with mock.patch.object(g, 'read_text', return_value='トップページ'), \
             mock.patch.object(g.cdp, 'find_bookmark_url', return_value=None), \
             mock.patch.object(g, 'run', side_effect=g.NeedsLogin('登入畫面')):
            reason = self._session()
        self.assertIn('手動登入', reason)
        snap = gbf_runtime.RT.snapshot()
        self.assertEqual(snap['session']['phase'], 'needs_login')
        self.assertEqual(snap['session']['phase_label'], '需要手動登入')
        self.assertFalse(snap['session']['running'])

    def test_needs_login_keeps_chrome_open_for_manual_login(self):
        with mock.patch.object(g, 'read_text', return_value='トップページ'), \
             mock.patch.object(g.cdp, 'find_bookmark_url', return_value=None), \
             mock.patch.object(g, 'run', side_effect=g.NeedsLogin('登入畫面')), \
             mock.patch.object(g, 'shutdown') as shutdown:
            reason = self._session(keep_chrome=False)
        self.assertIn('手動登入', reason)
        self.assertTrue(g.KEEP_CHROME)
        shutdown.assert_called_once_with()

    def test_run_raises_needs_login_instead_of_retrying(self):
        """登入畫面要在 run() 裡直接往上拋，不能被 `except Exception` 當成錯誤重試。"""
        g.TAB = FakeTab(texts=['ログインするアカウントを選択してください'])
        g.LIST_URL = 'https://game.granbluefantasy.jp/#quest/assist'
        with mock.patch.object(g, 'log'), mock.patch.object(g, 'scroll_top'):
            with self.assertRaises(g.NeedsLogin):
                g.run(dry=False)

    def test_no_candidate_logs_the_names_it_saw(self):
        """找不到候選時要說出「設定的名字」與「實際看到的名字」，不然查不下去。"""
        g.TAB = FakeTab(cards=[{'i': 0, 'name': '別のボス', 'count': 6, 'hp': 100.0,
                                'time': '00:10:00', 'request': '', 'top': 0, 'bottom': 100}])
        logs = []
        with mock.patch.object(g, 'log', side_effect=lambda *a: logs.append(' '.join(map(str, a)))), \
             mock.patch.object(g, 'ASSIST_PRESET', 4), \
             mock.patch.object(g, 'scroll_top'), \
             mock.patch.object(g, 'scroll_step', return_value=False), \
             mock.patch.object(g, '_scroll', return_value={'ok': True, 'after': 0, 'max': 0}), \
             mock.patch.object(g.time, 'sleep'):
            self.assertIsNone(g.find_candidate_on_list())
        joined = '\n'.join(logs)
        self.assertIn('沒有可打的候選', joined)
        self.assertIn('別のボス', joined)
        self.assertIn(g.CFG['raid_4'], joined)
        self.assertIn('Raid 名稱', joined)

    def test_card_scan_updates_the_cards_seen_stat(self):
        g.TAB = FakeTab(cards=[{'i': 0, 'name': g.CFG['raid_4'], 'count': 1, 'hp': 95.0,
                                'time': '00:10:00', 'request': '', 'top': 0, 'bottom': 100}])
        with mock.patch.object(g, 'log'), mock.patch.object(g, 'scroll_top'), \
             mock.patch.object(g, 'scroll_step', return_value=False), \
             mock.patch.object(g.time, 'sleep'):
            cand = g.find_candidate_on_list()
        self.assertIsNotNone(cand)
        self.assertEqual(gbf_runtime.RT.stats_get('cards_seen'), 1)

    def test_view_log_includes_the_raid_name(self):
        """view 那行要帶名稱 —— 沒有候選時第一個要看的就是它。"""
        g.TAB = FakeTab(cards=[{'i': 3, 'name': 'シエテＨＬ', 'count': 2, 'hp': 40.0,
                                'time': '00:10:00', 'request': 'r', 'top': 0, 'bottom': 100}])
        logs = []
        with mock.patch.object(g, 'log', side_effect=lambda *a: logs.append(' '.join(map(str, a)))), \
             mock.patch.object(g, 'scroll_top'), \
             mock.patch.object(g, 'scroll_step', return_value=False), \
             mock.patch.object(g, '_scroll', return_value={'ok': True, 'after': 0, 'max': 0}), \
             mock.patch.object(g.time, 'sleep'):
            g.find_candidate_on_list()
        self.assertTrue(any('シエテＨＬ' in line for line in logs), logs[:3])


# ===================== 不污染遊戲頁面的全域 =====================
class NoGlobalPollutionTests(unittest.TestCase):
    """R2：判斷「換 document 了沒」不該往頁面寫東西。"""

    def setUp(self):
        self._tab = g.TAB

    def tearDown(self):
        g.TAB = self._tab

    def test_document_token_changes_when_the_document_changes(self):
        tab = FakeTab()
        g.TAB = tab
        before = g.document_token()
        self.assertIsNotNone(before)
        tab.send('Page.reload')
        self.assertNotEqual(before, g.document_token())

    def test_document_token_returns_none_when_page_is_unreachable(self):
        g.TAB = FakeTab()
        with mock.patch.object(g, 'evaluate', side_effect=RuntimeError('gone')):
            self.assertIsNone(g.document_token())

    def test_reload_waits_via_performance_time_origin(self):
        tab = FakeTab(battle={'turn': '1', 'ready': True})
        g.TAB = tab
        with mock.patch.object(g.time, 'sleep'), mock.patch.object(g, 'log'):
            state = g.reload_and_wait_battle(timeout=10)
        self.assertIsNotNone(state)
        self.assertEqual(state.get('turn'), '1')
        joined = '\n'.join(tab.expressions)
        self.assertIn('performance.timeOrigin', joined)
        self.assertNotIn('__gbfReloadMark', joined)

    def test_module_never_assigns_to_a_window_global(self):
        """結構性檢查：gbf_cdp.py 不應該出現任何 `window.<name> =` 的寫入。"""
        with open(os.path.join(ROOT, 'gbf_cdp.py'), 'r', encoding='utf-8') as f:
            source = f.read()
        hits = re.findall(r'window\.[A-Za-z_$][\w$]*\s*=(?!=)', source)
        self.assertEqual(hits, [], '不該往遊戲頁面的 window 寫東西：%s' % hits)


# ===================== 長動畫跳過（full-auto 召喚／技能） =====================
class AnimationSkipTests(unittest.TestCase):
    """看到設定的招名／召喚名就 reload 跳過。

    點完 FULL 之後伺服器其實就結算完了，動畫只是 client 端的，reload 會直接
    抓到已經算好的狀態。
    """

    def setUp(self):
        self._tab = g.TAB
        self._markers = g.CFG['anim_skip_markers']
        self._skip_cutin = g.SKIP_CUTIN

    def tearDown(self):
        g.TAB = self._tab
        g.CFG['anim_skip_markers'] = self._markers
        g.SKIP_CUTIN = self._skip_cutin

    def test_skip_cutin_defaults_to_on(self):
        """預設開啟；--no-skip-cutin 可以關掉。"""
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument('--no-skip-cutin', action='store_true')
        self.assertFalse(parser.parse_args([]).no_skip_cutin)
        self.assertTrue(parser.parse_args(['--no-skip-cutin']).no_skip_cutin)
        self.assertTrue(g.SKIP_CUTIN, 'module 預設值要是 True')

    def test_cutin_selector_is_only_compiled_into_the_probe_when_enabled(self):
        tab = FakeTab(battle={'turn': '1', 'ready': True})
        g.TAB = tab
        g.SKIP_CUTIN = False
        g.battle_state()
        off = tab.expressions[-1]
        g.SKIP_CUTIN = True
        g.battle_state()
        on = tab.expressions[-1]
        self.assertNotIn('.prt-cutin', off, '關閉時不該每輪白做一次查詢')
        self.assertIn('.prt-cutin', on)

    def test_marker_is_found_in_real_page_text(self):
        g.TAB = FakeTab(texts=['バトル\nケーニヒ・ベシュテレン\n36%\n'])
        self.assertEqual(g.find_anim_marker(g.read_text()), 'ケーニヒ・ベシュテレン')

    def test_matching_ignores_case(self):
        g.CFG['anim_skip_markers'] = ('Fated Chain',)
        self.assertEqual(g.find_anim_marker('...\nFC fated chain 發動\n...'), 'Fated Chain')

    def test_normal_battle_text_does_not_match(self):
        self.assertIsNone(g.find_anim_marker('TURN 3\nFULL\n36%\n'))
        self.assertIsNone(g.find_anim_marker(None))
        self.assertIsNone(g.find_anim_marker(''))

    def test_markers_are_configurable_without_touching_code(self):
        self.assertTrue(g.CFG['anim_skip_markers'], '至少要有一個 marker')
        for marker in g.CFG['anim_skip_markers']:
            self.assertIsInstance(marker, str)
            self.assertTrue(marker.strip(), '空字串會 match 所有東西')

    # ---- anim_skip_reason：這裡是整段邏輯最容易寫錯的地方 ----
    def test_marker_wins_over_the_backup_timer(self):
        reason = g.anim_skip_reason('ケーニヒ・ベシュテレン', 0, 5.0, force_due=True)
        self.assertIn('ケーニヒ・ベシュテレン', reason)

    def test_backup_timer_fires_when_no_marker(self):
        reason = g.anim_skip_reason('TURN 1\nFULL', 0, 61.0, force_due=True)
        self.assertIn('61', reason)

    def test_nothing_happens_while_waiting_normally(self):
        self.assertIsNone(g.anim_skip_reason('TURN 1\nFULL', 0, 20.0, force_due=False))

    def test_reloads_are_capped_so_it_cannot_loop_forever(self):
        cap = g.CFG['anim_skip_max']
        self.assertGreater(cap, 0)
        self.assertIsNone(g.anim_skip_reason('ケーニヒ・ベシュテレン', cap, 999.0,
                                             force_due=True),
                          '達到上限之後就不能再用任何理由 reload')

    def test_reload_after_cap_still_stops_at_the_backup_timer(self):
        """上限用完 + 沒偵測到 -> 完全不 reload，讓原本的 90 秒逾時接手。"""
        cap = g.CFG['anim_skip_max']
        self.assertIsNone(g.anim_skip_reason('TURN 1', cap + 5, 500.0, force_due=True))

    # ---- wait_new_document ----
    def test_wait_new_document_detects_the_reload(self):
        tab = FakeTab()
        g.TAB = tab
        before = g.document_token()
        tab.send('Page.reload')                 # FakeTab 會讓 timeOrigin 前進
        with mock.patch.object(g.time, 'sleep'):
            self.assertTrue(g.wait_new_document(before, 5.0))

    def test_wait_new_document_times_out_without_a_new_document(self):
        g.TAB = FakeTab()
        before = g.document_token()
        with mock.patch.object(g.time, 'sleep'):
            self.assertFalse(g.wait_new_document(before, 0.0))

    def test_reload_and_wait_battle_still_needs_a_ready_battle(self):
        """reload 之後如果 FULL 一直沒出現，還是要回報失敗（不能無限等）。"""
        g.TAB = FakeTab(battle={'turn': '1', 'ready': False})
        clock = {'t': 0.0}

        def tick():
            clock['t'] += 10.0
            return clock['t']

        with mock.patch.object(g, 'reload'), mock.patch.object(g.time, 'sleep'), \
             mock.patch.object(g.time, 'time', side_effect=tick):
            self.assertIsNone(g.reload_and_wait_battle(timeout=10))


if __name__ == '__main__':
    unittest.main(verbosity=2)
