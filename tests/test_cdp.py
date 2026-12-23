# -*- coding: utf-8 -*-
"""離線測試：唔需要 Chrome、唔需要遊戲、唔會郁滑鼠。

- 真係開一個 localhost 假 WebSocket server 嚟驗證 CDP client 嘅 handshake／framing／
  id 對應（所以 `cdp.py` 唔係「只喺真 Chrome 度試過」）
- 掃 source 確認幾個反偵測前提（唔呼叫 Runtime.enable、唔加 --enable-automation、
  冇固定 9222 port）
- 驗遊戲邏輯（HP 門檻、卡片解析、最大3つ彈窗休息流程、座標轉換）
"""
import base64
import ast
import hashlib
import json
import os
import re
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cdp          # noqa: E402
import gbf_cdp as g  # noqa: E402


# ===================== 假 Chrome / 假 WebSocket =====================
class _Conn(object):
    """假 server 睇 client frame（client 一定要 masked）。"""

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
        """server -> client：唔會 mask。chunks>1 會故意切開幾段 sendall，考驗 client 緩衝。"""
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
                        raise ConnectionError('client 未 handshake 就收線')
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
            time.sleep(0.3)                          # 等 client 讀完 close 先收線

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
                events = session.events('Page.frameNavigated')   # events() 會 pop，所以要留住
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
        """只用 AST 抽真正嘅 string literal（唔受 docstring／註解影響）。"""
        with open(os.path.join(ROOT, name), 'r', encoding='utf-8') as f:
            tree = ast.parse(f.read())
        return [n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]

    def test_no_domain_enable_anywhere(self):
        for name in ('cdp.py', 'gbf_cdp.py'):
            tree = None
            with open(os.path.join(ROOT, name), 'r', encoding='utf-8') as f:
                tree = ast.parse(f.read())
            sent = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                        and node.func.attr in ('send', 'evaluate'):
                    for arg in node.args[:1]:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            sent.append(arg.value)
            self.assertNotIn('Runtime.enable', sent, '%s 唔應該 enable Runtime' % name)
            self.assertNotIn('Page.enable', sent, '%s 唔應該 enable Page' % name)
            self.assertNotIn('DOM.enable', sent, '%s 唔應該 enable DOM' % name)
            self.assertNotIn('Network.enable', sent, '%s 唔應該 enable Network' % name)

        cdp_strings = self._code_strings('cdp.py')
        for forbidden in ('--enable-automation', '--headless', '--headless=new',
                          '--disable-blink-features=AutomationControlled'):
            self.assertNotIn(forbidden, cdp_strings, 'cdp.py 唔應該加 %s' % forbidden)
        self.assertNotIn('--remote-debugging-port=9222', cdp_strings,
                         '唔好用固定 debug port 9222')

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
            s.bind(('127.0.0.1', port))       # 撞到就已佔用 -> OSError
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
                    {'type': 'url', 'name': '本', 'url': 'https://game.granbluefantasy.jp/#raid_list'}]},
                {'type': 'url', 'name': '其他', 'url': 'https://example.com/'}]}}}
            with open(os.path.join(td, 'Default', 'Bookmarks'), 'w', encoding='utf-8') as f:
                json.dump(data, f)
            self.assertEqual(cdp.find_bookmark_url('本', td),
                             'https://game.granbluefantasy.jp/#raid_list')
            self.assertIsNone(cdp.find_bookmark_url('唔存在', td))


# ===================== 遊戲邏輯 =====================
LIST_TXT = '救援依頼一覧\n新着マルチ\n救援検索\nシエテＨＬ\n1/6\n00:30:00\nalphaからの救援依頼\n'

MAX3_TXT = ('救援依頼一覧\n新着マルチ\n救援検索\n注意事項\n'
            'マルチバトル\n救援できるマルチバトルは最大3つまでです。\nOK\n')


class FakeTab(object):
    def __init__(self, texts=None, url='https://game.granbluefantasy.jp/#raid_list',
                 title='グランブルーファンタジー'):
        self.texts = list(texts or [])
        self.url = url
        self.title = title
        self.closed = False
        self.sent = []

    def evaluate(self, expression, timeout=None):
        if 'location.href' in expression:
            return self.url
        if 'document.title' in expression:
            return self.title
        if 'innerText' in expression:
            return self.texts.pop(0) if self.texts else ''
        return None

    def send(self, method, params=None, timeout=None):
        self.sent.append((method, params))
        return {}

    def close(self):
        self.closed = True


class GameLogicTests(unittest.TestCase):
    def setUp(self):
        self._tab = g.TAB
        self._vp = g._VP[0]
        g._VP[0] = (598, 894)

    def tearDown(self):
        g.TAB = self._tab
        g._VP[0] = self._vp

    def test_window_to_viewport_coords(self):
        self.assertEqual(g.page_xy(453, 387), (453, 277))
        self.assertEqual(g.page_xy(103, 505), (103, 395))

    def test_click_sends_full_trusted_mouse_sequence_in_viewport(self):
        tab = FakeTab()
        g.TAB = tab
        g._MOUSE[0], g._MOUSE[1] = 300, 300
        self.assertTrue(g.click(453, 387))
        types = [p['type'] for _, p in tab.sent]
        self.assertEqual(types[-3:], ['mouseMoved', 'mousePressed', 'mouseReleased'])
        self.assertIn('mouseMoved', types[:-3])          # 有 hover 路徑，唔係瞬間跳
        for _, params in tab.sent:
            self.assertEqual(params['pointerType'], 'mouse')
            self.assertLessEqual(params['x'], 598)
            self.assertLessEqual(params['y'], 894)
            self.assertGreaterEqual(params['y'], 0)
        self.assertEqual(tab.sent[-1][1]['buttons'], 0)
        self.assertEqual(tab.sent[-2][1]['buttons'], 1)

    def test_click_is_blocked_when_not_gbf_tab(self):
        tab = FakeTab(url='https://example.com/')
        g.TAB = tab
        self.assertFalse(g.click(453, 387))
        self.assertEqual([m for m, _ in tab.sent], [])

    def test_captcha_text_raises_and_stops(self):
        tab = FakeTab(texts=['Access Verification\nEnter the verification below.'])
        g.TAB = tab
        with self.assertRaises(g.CaptchaDetected):
            g.read_text()

    def test_hp_thresholds_and_priority(self):
        self.assertTrue(g.ok_cand({'hp': 50, 'count': 2, 'ym': 555}))
        self.assertFalse(g.ok_cand({'hp': 49.9, 'count': 2, 'ym': 555}))
        self.assertTrue(g.ok_cand({'hp': 90, 'count': 5, 'ym': 555}))
        self.assertFalse(g.ok_cand({'hp': 92.0, 'count': 6, 'ym': 555}))
        self.assertTrue(g.is_priority_candidate({'count': 1, 'hp': 90.0}))
        self.assertFalse(g.is_priority_candidate({'count': 2, 'hp': 99.0}))

    def test_parse_cards_keeps_broken_slot(self):
        txt = ('シエテＨＬ\n1/6\n00:30:00\nalphaからの救援依頼\n'
               'シエテＨＬ\ncountdown missing\n'
               'シエテＨＬ\n3/6\n00:20:00\ngammaからの救援依頼\n')
        cards = g.parse_cards(txt)
        self.assertEqual([c and c['name'] for c in cards], ['alpha', None, 'gamma'])

    def test_max3_dialog_detected_even_when_list_text_is_present(self):
        self.assertTrue(g.is_max3_dialog(MAX3_TXT))
        self.assertTrue(g.is_list_screen(MAX3_TXT))     # 呢個就係舊版空轉嘅原因
        self.assertFalse(g.is_max3_dialog(LIST_TXT))

    def test_max3_dialog_clicks_then_rests_then_returns_to_list(self):
        order = []
        g.TAB = FakeTab()
        with mock.patch.object(g, 'log'), \
             mock.patch.object(g, 'click',
                               side_effect=lambda *a: order.append(('click',) + a)), \
             mock.patch.object(g.time, 'sleep',
                               side_effect=lambda s: order.append(('sleep', s))), \
             mock.patch.object(g, 'return_to_list',
                               side_effect=lambda *a: order.append(('back',))):
            self.assertTrue(g.dismiss_max3_dialog(MAX3_TXT))
        self.assertEqual(order[0], ('click', g.CFG['dialog_max3_ok'][0], g.CFG['dialog_max3_ok'][1]))
        self.assertEqual(order[1][0], 'sleep')
        self.assertEqual(order[2], ('back',))
        lo, hi = g.CFG['max3_rest']
        self.assertTrue(lo <= order[1][1] <= hi)

    def test_max3_dialog_ignores_normal_list(self):
        g.TAB = FakeTab()
        with mock.patch.object(g, 'click') as click, \
             mock.patch.object(g.time, 'sleep') as sleep, \
             mock.patch.object(g, 'return_to_list') as back:
            self.assertFalse(g.dismiss_max3_dialog(LIST_TXT))
        click.assert_not_called()
        sleep.assert_not_called()
        back.assert_not_called()

    def test_scroll_js_is_syntactically_wired(self):
        top = g._scroll_js('el.scrollTop = 0;', 'window.scrollTo(0, 0);')
        down = g._scroll_js('el.scrollTop = before + 1;', 'window.scrollTo(0, b + 1);')
        for js in (top, down):
            self.assertIn('const el =', js)
            self.assertIn('window.scrollY', js)
            self.assertNotIn('window.scrollTo(0, el.scrollTop', js)
        self.assertIn('el.scrollTop = 0;', top)
        self.assertIn('before + 1', down)

    def test_turn_sim_crop_uses_viewport_coords(self):
        from PIL import Image
        import numpy as np
        img = Image.new('RGB', (598, 894), 0)
        ref = Image.open(os.path.join(ROOT, 'ref_turn1.png')).convert('L')
        img.paste(ref.convert('RGB'), (150, 118 - g.CFG['page_top']))
        self.assertGreater(g.turn_sim(img), 0.999)


if __name__ == '__main__':
    unittest.main(verbosity=2)
