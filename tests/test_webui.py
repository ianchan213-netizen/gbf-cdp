# -*- coding: utf-8 -*-
"""Web UI（控制台）的離線測試。

真的起一個 localhost HTTP 伺服器（用 ephemeral port）然後打它，不需要 Chrome、
不需要遊戲、不會移動滑鼠、不會真的開始刷本（`run_session` 會被換成假的）。

驗的重點：

- token／Host／Origin 這三道存取控制真的擋得住
- `/api/state` 的欄位與 `webui/API.md` 的契約一致
- SSE 會先送一次 state、日誌會即時推
- 設定的驗證、錯誤回報、寫檔、還原預設
- `/api/start`、`/api/stop`、`/api/pause` 真的把旗標設對
"""
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gbf_cdp        # noqa: E402
import gbf_config     # noqa: E402
import gbf_runtime    # noqa: E402
import gbf_webui      # noqa: E402

TOKEN = 'test-token-123'


class ServerHarness(object):
    """把 `gbf_webui.Handler` 掛在 ephemeral port 上，供測試打。"""

    def __init__(self):
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), gbf_webui.Handler)
        self.httpd.daemon_threads = True
        self.httpd.token = TOKEN
        self.httpd.verbose = False
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={'poll_interval': 0.05},
            daemon=True)
        self.thread.start()

    def stop(self):
        try:
            self.httpd.shutdown()
        except Exception:
            pass
        try:
            self.httpd.server_close()
        except Exception:
            pass

    def request(self, method, path, body=None, headers=None, token=TOKEN,
                host=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        head = {'Host': host or ('127.0.0.1:%d' % self.port)}
        if token is not None:
            head['X-GBF-Token'] = token
        if method == 'POST' and not any(k.lower() == 'origin' for k in (headers or {})):
            head['Origin'] = 'http://127.0.0.1:%d' % self.port
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            head['Content-Type'] = 'application/json'
        head.update(headers or {})
        try:
            conn.request(method, path, body=payload, headers=head)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, raw, dict(resp.getheaders())
        finally:
            conn.close()

    def json(self, method, path, body=None, **kw):
        status, raw, headers = self.request(method, path, body, **kw)
        try:
            return status, json.loads(raw.decode('utf-8'))
        except ValueError:
            return status, {'raw': raw.decode('utf-8', 'replace')}


class BaseCase(unittest.TestCase):
    def setUp(self):
        self._cfg = dict(gbf_cdp.CFG)
        self._rev = gbf_runtime.RT.config_rev
        self._tab = gbf_cdp.TAB
        gbf_runtime.RT.clear_stop()
        gbf_runtime.RT.set_paused(False)
        gbf_runtime.RT.session_finish('測試重置', phase='idle')
        self.server = ServerHarness()
        self.addCleanup(self.server.stop)

    def tearDown(self):
        gbf_cdp.CFG.clear()
        gbf_cdp.CFG.update(self._cfg)
        gbf_cdp._PROBE_CACHE.clear()
        gbf_runtime.RT.config_changed(self._rev)
        gbf_cdp.TAB = self._tab
        gbf_runtime.RT.clear_stop()
        gbf_runtime.RT.set_paused(False)
        gbf_runtime.RT.end_rest()
        gbf_runtime.RT.session_finish('測試結束', phase='idle')


# ===================== 控制台 port 不可與另一個 console 共用 =====================
class ConsolePortTests(unittest.TestCase):
    def _hold_port_with_reuseaddr(self):
        """模擬另一個 console（或任何帶 SO_REUSEADDR 的 listener）佔住一個 port。"""
        held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        held.bind(('127.0.0.1', 0))
        held.listen(1)
        self.addCleanup(held.close)
        return held.getsockname()[1]

    def test_pick_port_skips_a_port_held_by_another_console(self):
        port = self._hold_port_with_reuseaddr()
        picked = gbf_webui.pick_port(port, tries=20)
        self.assertNotEqual(picked, port)
        self.assertGreater(picked, port)

    def test_console_server_refuses_a_port_already_in_use(self):
        port = self._hold_port_with_reuseaddr()
        with self.assertRaises(OSError):
            srv = gbf_webui.ConsoleHTTPServer(('127.0.0.1', port), gbf_webui.Handler)
            srv.server_close()

    def test_ensure_std_streams_gives_pythonw_safe_streams(self):
        out, err = sys.stdout, sys.stderr
        tmp = tempfile.mkdtemp(prefix='gbf-stdio-test-')
        try:
            with mock.patch.object(gbf_webui, 'HERE', tmp):
                sys.stdout = None
                sys.stderr = None
                gbf_webui._ensure_std_streams()
                self.assertIsNotNone(sys.stdout)
                self.assertIsNotNone(sys.stderr)
                print('pythonw-safe')      # pythonw 原本會在這裡拋 AttributeError
        finally:
            sys.stdout, sys.stderr = out, err
            shutil.rmtree(tmp, ignore_errors=True)


# ===================== 存取控制 =====================
class AccessControlTests(BaseCase):
    def test_root_does_not_need_token(self):
        status, raw, _h = self.server.request('GET', '/', token=None)
        self.assertEqual(status, 200)
        self.assertIn(b'<html', raw.lower())

    def test_api_without_token_is_401(self):
        status, data = self.server.json('GET', '/api/state', token=None)
        self.assertEqual(status, 401)
        self.assertEqual(data['ok'], False)

    def test_api_with_wrong_token_is_401(self):
        status, _data = self.server.json('GET', '/api/state', token='nope')
        self.assertEqual(status, 401)

    def test_token_can_come_from_query_string(self):
        status, data = self.server.json('GET', '/api/state?t=%s' % TOKEN, token=None)
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])

    def test_foreign_host_header_is_rejected(self):
        status, data = self.server.json('GET', '/api/state', host='evil.example.com')
        self.assertEqual(status, 403)
        self.assertIn('Host', data['error'])

    def test_post_with_foreign_origin_is_rejected(self):
        status, data = self.server.json('POST', '/api/stop', {'mode': 'safe'},
                                        headers={'Origin': 'http://evil.example.com'})
        self.assertEqual(status, 403)

    def test_post_with_same_origin_is_allowed(self):
        status, _data = self.server.json(
            'POST', '/api/log/mark', {'text': 'x'},
            headers={'Origin': 'http://127.0.0.1:%d' % self.server.port})
        self.assertEqual(status, 200)

    def test_post_without_origin_is_rejected(self):
        status, data = self.server.json(
            'POST', '/api/log/mark', {'text': 'x'}, headers={'Origin': ''})
        self.assertEqual(status, 403)

    def test_post_with_bad_content_length_is_rejected(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
        try:
            conn.putrequest('POST', '/api/log/mark')
            conn.putheader('Host', '127.0.0.1:%d' % self.server.port)
            conn.putheader('X-GBF-Token', TOKEN)
            conn.putheader('Origin', 'http://127.0.0.1:%d' % self.server.port)
            conn.putheader('Content-Length', 'bad')
            conn.endheaders()
            response = conn.getresponse()
            body = json.loads(response.read().decode('utf-8'))
            self.assertEqual(response.status, 400)
            self.assertIn('Content-Length', body['error'])
        finally:
            conn.close()

    def test_verbose_log_redacts_query_token(self):
        output = []
        class Stream(object):
            def write(self, value):
                output.append(value)
        handler = object.__new__(gbf_webui.Handler)
        handler.server = type('Server', (), {'verbose': True})()
        handler.address_string = lambda: '127.0.0.1'
        with mock.patch.object(gbf_webui.sys, 'stderr', Stream()):
            handler.log_message('"GET /api/events?t=secret-token HTTP/1.1" 200 -')
        self.assertNotIn('secret-token', ''.join(output))
        self.assertIn('<redacted>', ''.join(output))

    def test_path_traversal_is_blocked(self):
        for path in ('/static/../gbf_cdp.py', '/static/%2e%2e/gbf_cdp.py',
                     '/static/..%2fgbf_cdp.py', '/static/app.py'):
            status, _raw, _h = self.server.request('GET', path, token=None)
            self.assertEqual(status, 404, '不該被服務：%s' % path)


# ===================== /api/state 契約 =====================
class StateContractTests(BaseCase):
    def test_state_has_every_documented_section(self):
        status, data = self.server.json('GET', '/api/state')
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        for key in ('now', 'server', 'session', 'options', 'stats', 'stop',
                    'chrome', 'log', 'config'):
            self.assertIn(key, data, 'state 少了 %s' % key)
        for key in ('running', 'paused', 'phase', 'phase_label', 'phase_since',
                    'started_at', 'finished_at', 'stop_requested', 'stop_mode',
                    'reason'):
            self.assertIn(key, data['session'], 'session 少了 %s' % key)
        for key in ('battles_done', 'max_battles', 'turn', 'candidate',
                    'polls_last', 'text_reads_last', 'anim_skips_last',
                    'rest_remaining', 'rest_total', 'last_error', 'last_action',
                    'trail'):
            self.assertIn(key, data['stats'], 'stats 少了 %s' % key)
        for key in ('port', 'profile', 'connected', 'url', 'title'):
            self.assertIn(key, data['chrome'])
        for key in ('seq', 'count', 'file', 'file_size', 'file_lines'):
            self.assertIn(key, data['log'])

    def test_options_always_complete(self):
        _status, data = self.server.json('GET', '/api/state')
        for key in gbf_cdp.SESSION_DEFAULTS:
            self.assertIn(key, data['options'])

    def test_phase_label_is_chinese(self):
        gbf_runtime.RT.set_phase('battle')
        _status, data = self.server.json('GET', '/api/state')
        self.assertEqual(data['session']['phase'], 'battle')
        self.assertEqual(data['session']['phase_label'], '戰鬥中')

    def test_paused_is_reflected_in_phase(self):
        gbf_runtime.RT.set_running(True)
        gbf_runtime.RT.set_phase('list')
        gbf_runtime.RT.set_paused(True)
        _status, data = self.server.json('GET', '/api/state')
        self.assertEqual(data['session']['phase'], 'paused')
        self.assertTrue(data['session']['paused'])

    def test_running_is_false_when_no_session_thread(self):
        gbf_runtime.RT.set_running(True)        # 假裝在跑，但其實沒有執行緒
        _status, data = self.server.json('GET', '/api/state')
        self.assertFalse(data['session']['running'])


# ===================== 日誌 =====================
class LogTests(BaseCase):
    def test_log_roundtrip_and_since(self):
        first = gbf_runtime.RT.emit('第一行')
        second = gbf_runtime.RT.emit('第二行')
        _status, data = self.server.json('GET', '/api/log?since=%d' % first['seq'])
        texts = [e['text'] for e in data['entries']]
        self.assertIn('第二行', texts)
        self.assertNotIn('第一行', texts)
        self.assertEqual(data['next'], second['seq'])

    def test_log_search_and_level_filter(self):
        gbf_runtime.RT.emit('普通訊息')
        gbf_runtime.RT.emit('！這是警告')
        gbf_runtime.RT.emit('ERR 這是錯誤')
        # 中文查詢字串要自己 percent-encode（瀏覽器會做，http.client 不會）
        _status, data = self.server.json(
            'GET', '/api/log?limit=2000&q=' + quote('警告'))
        self.assertEqual([e['text'] for e in data['entries']], ['！這是警告'])
        _status, data = self.server.json('GET', '/api/log?limit=2000&level=error')
        self.assertEqual([e['text'] for e in data['entries']], ['ERR 這是錯誤'])
        # warn 級別要看得到 warn + error
        _status, data = self.server.json('GET', '/api/log?limit=2000&level=warn')
        self.assertEqual(len(data['entries']), 2)

    def test_level_inference_from_old_log_habits(self):
        self.assertEqual(gbf_runtime._infer_level('普通'), 'info')
        self.assertEqual(gbf_runtime._infer_level('！現在不是 GBF 分頁'), 'warn')
        self.assertEqual(gbf_runtime._infer_level('！' * 5 + ' 安全停止'), 'error')

    def test_mark_endpoint_writes_a_line(self):
        status, data = self.server.json('POST', '/api/log/mark', {'text': '測試開始'})
        self.assertEqual(status, 200)
        self.assertIn('seq', data)
        _status, listing = self.server.json('GET', '/api/log?since=%d' % (data['seq'] - 1))
        self.assertIn('測試開始', listing['entries'][0]['text'])

    def test_log_file_view_and_download(self):
        path = os.path.join(tempfile.gettempdir(), 'gbf-webui-test.log')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('17:00:00 第一行\n17:00:01 ！第二行\n')
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        gbf_runtime.RT.attach_log_file(path)
        _status, data = self.server.json('GET', '/api/log/file?tail=50')
        self.assertEqual(data['total_lines'], 2)
        self.assertEqual(len(data['entries']), 2)
        self.assertEqual(data['entries'][0]['ts'], '17:00:00')
        status, raw, headers = self.server.request('GET', '/api/log/download')
        self.assertEqual(status, 200)
        self.assertIn('attachment', headers.get('Content-Disposition', ''))
        self.assertIn('第一行', raw.decode('utf-8'))
        # 還原成專案的日誌檔，免得後面別的測試找不到它
        gbf_runtime.RT.attach_log_file(gbf_cdp.LOG_FILE)

    def test_log_ring_buffer_overflow_is_reported(self):
        cap = gbf_runtime.LOG_CAPACITY
        for i in range(cap + 5):
            gbf_runtime.RT.emit('填滿 %d' % i)
        _status, data = self.server.json('GET', '/api/log?since=0&limit=1')
        self.assertTrue(data['truncated'])
        _status, data = self.server.json('GET', '/api/log?since=1&limit=10')
        self.assertTrue(data['reset'], '舊資料被丟掉時要回報 reset')


# ===================== SSE =====================
class SseTests(BaseCase):
    def setUp(self):
        super().setUp()
        self._streams = []
        self.addCleanup(self._close_streams)

    def _close_streams(self):
        # 兩個都要關：http.client 的 HTTPResponse 握著 sock.makefile()，
        # 只 conn.close() 的話 socket 其實還活著（對端也就不會送 RST）。
        for conn, resp in self._streams:
            try:
                resp.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        self._streams = []

    def _open_stream(self, path):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=15)
        conn.request('GET', path, headers={'Host': '127.0.0.1:%d' % self.server.port})
        resp = conn.getresponse()
        self._streams.append((conn, resp))
        return conn, resp

    def test_first_event_is_state(self):
        conn, resp = self._open_stream('/api/events?t=%s' % TOKEN)
        try:
            self.assertEqual(resp.status, 200)
            self.assertIn('text/event-stream', resp.getheader('Content-Type'))
            chunk = resp.read(400)
            self.assertIn(b'event: state', chunk)
            self.assertIn(b'"session"', chunk)
        finally:
            conn.close()

    def test_log_lines_are_pushed_live(self):
        # 只訂閱「連上之後」的新日誌；不指定 since 會先重送整個 ring buffer
        # （前面的 LogTests 已把它填滿 2000 筆），現場測試很容易讀不完而偶爾 timeout。
        since = gbf_runtime.RT.snapshot()['log']['seq']
        conn, resp = self._open_stream('/api/events?t=%s&since=%d' % (TOKEN, since))
        try:
            resp.read(400)                        # 先把第一個 state 吃掉
            gbf_runtime.RT.emit('SSE 即時訊息')
            deadline = time.time() + 5
            seen = b''
            while time.time() < deadline and b'SSE' not in seen:
                seen += resp.read(200)
            self.assertIn('SSE 即時訊息'.encode('utf-8'), seen)
            self.assertIn(b'event: log', seen)
        finally:
            conn.close()

    def test_stream_requires_token(self):
        _conn, resp = self._open_stream('/api/events')
        self.assertEqual(resp.status, 401)

    def test_too_many_streams_is_503(self):
        """每個 SSE 連線都占一個執行緒，所以要擋上限（見 webui/API.md §3）。"""
        with mock.patch.object(gbf_webui, 'MAX_SSE', 0):
            _conn, resp = self._open_stream('/api/events?t=%s' % TOKEN)
            self.assertEqual(resp.status, 503)
            body = json.loads(resp.read().decode('utf-8'))
            self.assertFalse(body['ok'])

    def test_stream_slots_are_released(self):
        conn, resp = self._open_stream('/api/events?t=%s' % TOKEN)
        self.assertEqual(resp.status, 200)
        resp.read(200)
        resp.close()
        conn.close()
        deadline = time.time() + 5
        while time.time() < deadline and gbf_webui.SSE_CLIENTS[0]:
            time.sleep(0.05)
        self.assertEqual(gbf_webui.SSE_CLIENTS[0], 0, 'SSE 連線數沒有釋放')


# ===================== 設定 =====================
class ConfigTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp(prefix='gbf-webui-config-')
        self.path = os.path.join(self.dir, 'config.json')
        self.addCleanup(shutil.rmtree, self.dir, True)
        patcher = mock.patch.object(gbf_config, 'config_path', return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_schema_is_complete_and_renderable(self):
        _status, data = self.server.json('GET', '/api/config')
        self.assertTrue(data['ok'])
        keys = [item['key'] for item in data['schema']]
        self.assertEqual(sorted(keys), sorted(gbf_config.DEFAULTS.keys()))
        for item in data['schema']:
            self.assertIn(item['type'], ('str', 'int', 'float', 'bool', 'str_list',
                                         'point', 'rect', 'range', 'pairs_int'))
            for field in ('group', 'label', 'help', 'default', 'advanced'):
                self.assertIn(field, item, '%s 少了 %s' % (item['key'], field))
            self.assertTrue(item['label'])
            self.assertTrue(item['help'])
        self.assertEqual(data['values'], gbf_webui.default_values())

    def test_values_are_json_safe(self):
        _status, data = self.server.json('GET', '/api/config')
        json.dumps(data['values'])            # 不該丟 TypeError（tuple 要轉成 list）
        self.assertIsInstance(data['values']['hp_thresholds'], list)
        self.assertIsInstance(data['values']['max3_rest'], list)

    def test_patch_values_applies_and_persists(self):
        status, data = self.server.json('POST', '/api/config',
                                        {'values': {'raid_2': '測試ＨＬ',
                                                    'battle_turn_wait': 45.0,
                                                    'text_every': 4}})
        self.assertEqual(status, 200)
        self.assertEqual(gbf_cdp.CFG['raid_2'], '測試ＨＬ')
        self.assertEqual(gbf_cdp.CFG['battle_turn_wait'], 45.0)
        self.assertTrue(os.path.exists(self.path))
        with open(self.path, 'r', encoding='utf-8') as f:
            saved = json.load(f)
        # 只有與預設不同的欄位會被寫進檔案（text_every 的預設就是 4，所以不存）
        self.assertEqual(saved['values']['raid_2'], '測試ＨＬ')
        self.assertEqual(saved['values']['battle_turn_wait'], 45.0)
        self.assertNotIn('text_every', saved['values'])

    def test_each_rescue_preset_raid_name_is_editable_independently(self):
        self.assertEqual(gbf_cdp.CFG['raid_2'], '邂逅、黒銀の翼HL')
        self.assertEqual(gbf_cdp.CFG['raid_3'], '禁望：ナロフィルミダス')
        self.assertEqual(gbf_cdp.CFG['raid_4'], 'シエテＨＬ')
        status, data = self.server.json(
            'POST', '/api/config',
            {'values': {'raid_2': 'A', 'raid_3': 'B', 'raid_4': 'C'}})
        self.assertEqual(status, 200)
        self.assertEqual(gbf_cdp.CFG['raid_2'], 'A')
        self.assertEqual(gbf_cdp.CFG['raid_3'], 'B')
        self.assertEqual(gbf_cdp.CFG['raid_4'], 'C')
        with open(self.path, 'r', encoding='utf-8') as f:
            saved = json.load(f)
        self.assertEqual(saved['values']['raid_2'], 'A')
        self.assertEqual(saved['values']['raid_3'], 'B')
        self.assertEqual(saved['values']['raid_4'], 'C')

    def test_composite_values_keep_python_shape(self):
        self.server.json('POST', '/api/config',
                         {'values': {'hp_thresholds': [[1, 90], [3, 60]],
                                     'max3_rest': [10.0, 20.0]}})
        self.assertEqual(gbf_cdp.CFG['hp_thresholds'], ((1, 90), (3, 60)))
        self.assertEqual(gbf_cdp.CFG['max3_rest'], (10.0, 20.0))

    def test_bad_value_returns_field_errors_and_changes_nothing(self):
        before = gbf_cdp.CFG['battle_turn_wait']
        status, data = self.server.json('POST', '/api/config',
                                        {'values': {'battle_turn_wait': 1.0,
                                                    'notify_popup': 'yes'}})
        self.assertEqual(status, 400)
        self.assertIn('battle_turn_wait', data['fields'])
        self.assertIn('notify_popup', data['fields'])
        self.assertEqual(gbf_cdp.CFG['battle_turn_wait'], before)

    def test_unknown_key_is_rejected(self):
        status, data = self.server.json('POST', '/api/config',
                                        {'values': {'沒有這個設定': 1}})
        self.assertEqual(status, 400)
        self.assertIn('沒有這個設定', data['fields'])

    def test_config_rev_increases(self):
        _status, before = self.server.json('GET', '/api/config')
        self.server.json('POST', '/api/config', {'values': {'raid_2': 'A'}})
        _status, after = self.server.json('GET', '/api/config')
        self.assertGreater(after['rev'], before['rev'])
        self.assertEqual(after['rev'], gbf_runtime.RT.config_rev)

    def test_atomic_config_replace_failure_preserves_previous_file_and_cleans_temp(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write('{"previous": true}\n')
        with mock.patch.object(gbf_config.os, 'replace', side_effect=OSError('replace failed')):
            with self.assertRaisesRegex(OSError, 'replace failed'):
                gbf_config.save({}, self.path)
        with open(self.path, 'r', encoding='utf-8') as f:
            self.assertEqual(f.read(), '{"previous": true}\n')
        self.assertEqual(os.listdir(self.dir), ['config.json'])

    def test_reset_restores_defaults(self):
        self.server.json('POST', '/api/config', {'values': {'raid_2': 'X'}})
        status, data = self.server.json('POST', '/api/config/reset', {'all': True})
        self.assertEqual(status, 200)
        self.assertEqual(gbf_cdp.CFG['raid_2'], gbf_config.DEFAULTS['raid_2'])
        self.assertEqual(data['values']['raid_2'], gbf_config.DEFAULTS['raid_2'])

    def test_reset_single_key(self):
        self.server.json('POST', '/api/config',
                         {'values': {'raid_2': 'X', 'text_every': 9}})
        self.server.json('POST', '/api/config/reset', {'keys': ['raid_2']})
        self.assertEqual(gbf_cdp.CFG['raid_2'], gbf_config.DEFAULTS['raid_2'])
        self.assertEqual(gbf_cdp.CFG['text_every'], 9)

    def test_corrupt_config_file_falls_back_to_defaults(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write('{ 這不是 JSON')
        values, warnings = gbf_config.load(self.path)
        self.assertEqual(values, {})
        self.assertTrue(warnings)

    def test_partial_file_only_overrides_listed_keys(self):
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'values': {'raid_2': '只有這個'}}, f)
        values, warnings = gbf_config.load(self.path)
        self.assertEqual(warnings, [])
        self.assertEqual(values, {'raid_2': '只有這個'})


# ===================== 執行控制 =====================
class SessionControlTests(BaseCase):
    def test_immediate_stop_wakes_long_runtime_wait(self):
        runtime = gbf_runtime.Runtime()
        ready = threading.Event()
        result = []

        def wait_long():
            ready.set()
            result.append(runtime.sleep_i(30.0))

        worker = threading.Thread(target=wait_long)
        worker.start()
        self.assertTrue(ready.wait(1.0))
        started = time.monotonic()
        runtime.request_stop('now')
        worker.join(0.3)
        self.assertFalse(worker.is_alive(), '立即停止應該喚醒等待中的工作')
        self.assertEqual(result, [False])
        self.assertLess(time.monotonic() - started, 0.3)

    def setUp(self):
        super().setUp()
        self.calls = []

        def fake_run_session(opts):
            self.calls.append(opts)
            gbf_runtime.RT.session_start(opts)
            gbf_runtime.RT.set_phase('list')
            while not gbf_runtime.RT.stop_requested:
                time.sleep(0.02)
            # 模擬真的收尾需要一點時間，避免連續兩個 /api/stop 之間執行緒已死亡
            # 而讓測試偶爾看到 409（stop_mode 停留在前一個值）。
            time.sleep(0.2)
            return '使用者安全停止'

        patcher = mock.patch.object(gbf_cdp, 'run_session', fake_run_session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_start_then_stop_round_trip(self):
        status, _data = self.server.json('POST', '/api/start', {'max_battles': 2})
        self.assertEqual(status, 200)
        deadline = time.time() + 5
        while time.time() < deadline and not gbf_webui.SESSIONS.running:
            time.sleep(0.02)
        self.assertTrue(gbf_webui.SESSIONS.running)
        _status, data = self.server.json('GET', '/api/state')
        self.assertTrue(data['session']['running'])

        status, data = self.server.json('POST', '/api/stop', {'mode': 'safe'})
        self.assertEqual(status, 200)
        self.assertEqual(data['mode'], 'safe')
        self.assertTrue(gbf_runtime.RT.stop_requested)
        self.assertTrue(gbf_webui.SESSIONS.wait(5))
        self.assertEqual(self.calls[0]['max_battles'], 2)

    def test_options_are_normalised(self):
        self.server.json('POST', '/api/start',
                         {'max_battles': '-3', 'port': '51234', 'dry': 1,
                          'assist_preset': 4})
        deadline = time.time() + 5
        while time.time() < deadline and not self.calls:
            time.sleep(0.02)
        opts = self.calls[0]
        self.assertEqual(opts['max_battles'], 0)      # 負數 -> 0 = 不限
        self.assertEqual(opts['port'], 51234)
        self.assertEqual(opts['assist_preset'], 4)
        self.assertTrue(opts['dry'])
        self.assertFalse(opts['keep_chrome'])
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

    def test_assist_preset_defaults_and_rejects_unknown_values(self):
        self.server.json('POST', '/api/start', {})
        deadline = time.time() + 5
        while time.time() < deadline and not self.calls:
            time.sleep(0.02)
        self.assertEqual(self.calls[0]['assist_preset'], 1)
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

        self.server.json('POST', '/api/start', {'assist_preset': 99})
        deadline = time.time() + 5
        while time.time() < deadline and len(self.calls) < 2:
            time.sleep(0.02)
        self.assertEqual(self.calls[1]['assist_preset'], 1)
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

    def test_double_start_is_409(self):
        self.server.json('POST', '/api/start', {})
        deadline = time.time() + 5
        while time.time() < deadline and not gbf_webui.SESSIONS.running:
            time.sleep(0.02)
        status, data = self.server.json('POST', '/api/start', {})
        self.assertEqual(status, 409)
        self.assertIn('執行中', data['error'])
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

    def test_stop_without_session_is_409(self):
        status, data = self.server.json('POST', '/api/stop', {'mode': 'safe'})
        self.assertEqual(status, 409)
        self.assertIn('沒有在執行', data['error'])

    def test_one_cycle_endpoint_is_exclusive_and_uses_fixed_safe_options(self):
        status, data = self.server.json('POST', '/api/one_cycle', {'loop': True})
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertIs(data['loop'], True)
        deadline = time.time() + 5
        while time.time() < deadline and not self.calls:
            time.sleep(0.02)
        opts = self.calls[0]
        self.assertIs(opts['one_cycle'], True)
        self.assertIs(opts['one_cycle_loop'], True)
        self.assertIs(opts['no_cleanup'], True)
        self.assertIs(opts['dry'], False)

        status, data = self.server.json('POST', '/api/one_cycle', {})
        self.assertEqual(status, 409)
        self.assertIn('執行中', data['error'])
        status, _data = self.server.json('POST', '/api/start', {})
        self.assertEqual(status, 409, '單次流程進行中，一般「開始」也要被擋下')
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

        self.assertTrue(all('one_cycle' in options and 'one_cycle_loop' in options
                            for options in self.calls))

        status, _data = self.server.json('POST', '/api/start', {})
        self.assertEqual(status, 200)
        deadline = time.time() + 5
        while time.time() < deadline and len(self.calls) < 2:
            time.sleep(0.02)
        status, _data = self.server.json('POST', '/api/one_cycle', {})
        self.assertEqual(status, 409, '一般刷本進行中，單次流程也要被擋下')
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

        # body 不帶 loop（預設）就要是單次，不能沿用上一個請求的 true。
        status, data = self.server.json('POST', '/api/one_cycle', {})
        self.assertEqual(status, 200)
        self.assertIs(data['loop'], False)
        deadline = time.time() + 5
        while time.time() < deadline and len(self.calls) < 3:
            time.sleep(0.02)
        self.assertIs(self.calls[2]['one_cycle_loop'], False)
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

    def test_one_cycle_endpoint_validates_and_forwards_target_url(self):
        custom = 'https://game.granbluefantasy.jp/#quest/supporter/123456/2'
        status, data = self.server.json(
            'POST', '/api/one_cycle', {'url': custom + '/', 'loop': True})
        self.assertEqual(status, 200)
        self.assertEqual(data['url'], custom)
        deadline = time.time() + 5
        while time.time() < deadline and not self.calls:
            time.sleep(0.02)
        self.assertEqual(self.calls[0]['one_cycle_url'], custom)
        self.assertIs(self.calls[0]['one_cycle_loop'], True)
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

        for bad in ('https://evil.example/#quest/supporter/1/2',
                    'http://game.granbluefantasy.jp/#quest/supporter/1/2',
                    'https://game.granbluefantasy.jp/#quest/index/0/0/1'):
            status, data = self.server.json('POST', '/api/one_cycle', {'url': bad})
            self.assertEqual(status, 400, repr(bad))
            self.assertIn('目標網址', data['error'])
        self.assertEqual(len(self.calls), 1, '不合法的網址不應啟動 session')

    def test_pause_and_resume(self):
        self.server.json('POST', '/api/start', {})
        deadline = time.time() + 5
        while time.time() < deadline and not gbf_webui.SESSIONS.running:
            time.sleep(0.02)
        status, data = self.server.json('POST', '/api/pause', {'paused': True})
        self.assertEqual(status, 200)
        self.assertTrue(data['paused'])
        self.assertTrue(gbf_runtime.RT.paused)
        _status, state = self.server.json('GET', '/api/state')
        self.assertEqual(state['session']['phase'], 'paused')
        self.server.json('POST', '/api/pause', {'paused': False})
        self.assertFalse(gbf_runtime.RT.paused)
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        gbf_webui.SESSIONS.wait(5)

    def test_stop_mode_now_wins_over_safe(self):
        self.server.json('POST', '/api/start', {})
        deadline = time.time() + 5
        while time.time() < deadline and not gbf_webui.SESSIONS.running:
            time.sleep(0.02)
        self.server.json('POST', '/api/stop', {'mode': 'safe'})
        self.server.json('POST', '/api/stop', {'mode': 'now'})
        self.assertEqual(gbf_runtime.RT.stop_mode, 'now')
        gbf_webui.SESSIONS.wait(5)

    def test_shutdown_api_stops_the_console_server(self):
        status, data = self.server.json('POST', '/api/shutdown', {})
        self.assertEqual(status, 200)
        self.assertIs(data['ok'], True)
        deadline = time.time() + 5
        while time.time() < deadline and self.server.thread.is_alive():
            time.sleep(0.05)
        self.assertFalse(self.server.thread.is_alive(),
                         'shutdown API 應讓 serve_forever 結束')


# ===================== Chrome 查詢 =====================
class ChromeTests(BaseCase):
    def test_targets_without_chrome_is_not_an_error(self):
        with mock.patch.object(gbf_cdp, 'find_live_port', return_value=None):
            status, data = self.server.json('GET', '/api/chrome/targets')
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertFalse(data['alive'])
        self.assertEqual(data['targets'], [])

    def test_targets_are_listed(self):
        fake = [{'type': 'page', 'title': 'グランブルー', 'url': 'https://x', 'id': '1'},
                {'type': 'other', 'title': '', 'url': '', 'id': '2'}]
        with mock.patch.object(gbf_cdp, 'find_live_port', return_value=1234), \
             mock.patch.object(gbf_cdp.cdp, 'list_targets', return_value=fake):
            _status, data = self.server.json('GET', '/api/chrome/targets')
        self.assertTrue(data['alive'])
        self.assertEqual(len(data['targets']), 2)
        self.assertEqual(data['port'], 1234)


# ===================== 前端檔案 =====================
class FrontendAssetTests(BaseCase):
    def test_local_background_image_is_served_and_used_by_css(self):
        with open(os.path.join(gbf_webui.WEB_DIR, 'style.css'), 'r', encoding='utf-8') as f:
            css = f.read()
        self.assertIn('url("/static/bg.png")', css)
        self.assertNotIn('http://', css.replace('http://www.w3.org', ''))
        status, raw, headers = self.server.request('GET', '/static/bg.png', token=None)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('Content-Type'), 'image/png')
        self.assertTrue(raw.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertGreater(len(raw), 10000)

    def test_start_form_has_the_assist_preset_selector(self):
        status, raw, _h = self.server.request('GET', '/', token=None)
        self.assertEqual(status, 200)
        index = raw.decode('utf-8')
        for needle in ('id="opt-assist-preset"', 'value="1" selected',
                       'value="2"', 'value="3"', 'value="4"', 'id="st-preset"',
                       'id="start-options-hint"', 'id="btn-one-cycle"',
                       'id="btn-one-cycle-loop"', 'id="one-cycle-msg"',
                       'id="one-cycle-url"', '/#quest/supporter/104061/3', 'TURN 2',
                       'id="btn-shutdown"'):
            self.assertIn(needle, index)
        status, raw, _headers = self.server.request('GET', '/static/app.js', token=None)
        self.assertEqual(status, 200)
        app = raw.decode('utf-8')
        for needle in ('assist_preset: assistPreset', 'opt-assist-preset', 'st-preset',
                       'START_OPTIONS_KEY', 'restoreStartOptions', 'saveStartOptions',
                       '/api/one_cycle', 'btn-one-cycle', 'btn-one-cycle-loop',
                       'one-cycle-msg', 'submitOneCycle', 'readOneCycleUrl',
                       'one-cycle-url', '/api/shutdown', 'btn-shutdown'):
            self.assertIn(needle, app)

    def test_index_and_assets_are_served(self):
        status, raw, _h = self.server.request('GET', '/', token=None)
        self.assertEqual(status, 200)
        self.assertIn(b'<html', raw.lower())
        for name in ('app.js', 'style.css'):
            status, raw, headers = self.server.request('GET', '/static/' + name, token=None)
            self.assertEqual(status, 200, '%s 沒有被服務' % name)
            self.assertTrue(raw)
            self.assertIn('charset=utf-8', headers.get('Content-Type', ''))

    def test_frontend_has_no_external_resources(self):
        """契約要求：完全離線可用，不得引用任何 CDN／外部網址。"""
        index = os.path.join(gbf_webui.WEB_DIR, 'index.html')
        app = os.path.join(gbf_webui.WEB_DIR, 'app.js')
        blob = ''
        for path in (index, app):
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8', errors='replace') as f:
                    blob += f.read() + '\n'
        for needle in ('http://cdn', 'https://cdn', '//cdn.', 'unpkg.com',
                       'jsdelivr', 'googleapis', 'cdnjs', 'fonts.gstatic',
                       'http://127.0.0.1:8', 'localhost:3000'):
            self.assertNotIn(needle, blob, '前端不該引用外部資源：%s' % needle)
        # 頁面上的 http(s) 只允許註解或文字裡出現，不能是 src/href 的來源
        import re
        for match in re.findall(r'(?:src|href)\s*=\s*["\'](https?://[^"\']+)', blob):
            self.fail('前端引用了外部資源：%s' % match)


if __name__ == '__main__':
    unittest.main(verbosity=2)
