# -*- coding: utf-8 -*-
"""真實 Chrome 整合測試：GBF 控制台（本機 Web UI）。

不需要遊戲、不需要你的 Chrome profile：這裡自己起一個控制台伺服器
（ephemeral port、固定測試 token），再開一個 `--headless=new` 的 Chrome
（獨立 temp profile）連上去，用 CDP 在**真的頁面**裡跑 JS 驗證：

    靜態檔案 -> token -> REST -> SSE -> 前端渲染 -> 按鈕狀態 -> 設定表單

用法：
    python tests/live_webui.py                 # headless，只跑檢查
    python tests/live_webui.py --shots         # 額外把四個分頁截圖存到 temp
    python tests/live_webui.py --shots-dir D:\\shots

exit code 0 = 全部通過。
"""

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cdp              # noqa: E402
import gbf_runtime      # noqa: E402
import gbf_webui        # noqa: E402

TOKEN = 'livetest-token'
CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('  [%s] %s%s' % ('OK  ' if ok else 'FAIL', name,
                           ('  <- %s' % detail) if detail and not ok else ''))
    return ok


class ConsoleServer(object):
    """在測試行程內真的跑一個控制台伺服器。"""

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

    @property
    def url(self):
        return 'http://127.0.0.1:%d/?t=%s' % (self.port, TOKEN)

    def stop(self):
        try:
            self.httpd.shutdown()
        except Exception:
            pass
        try:
            self.httpd.server_close()
        except Exception:
            pass


class Browser(object):
    """headless Chrome + CDP session（刻意與 gbf_cdp 用同一套 client）。"""

    def __init__(self, url, headed=False, size='1440,1000'):
        self.profile = tempfile.mkdtemp(prefix='gbf-webui-chrome-')
        self.port = cdp.free_port()
        extra = ['--disable-gpu', '--window-size=%s' % size]
        if not headed:
            extra.insert(0, '--headless=new')
        self.proc = cdp.launch_chrome(self.port, self.profile, url='about:blank',
                                      extra=tuple(extra))
        self.session = None
        if not cdp.wait_debug_port(self.port, timeout=45.0):
            raise RuntimeError('等不到 headless Chrome 的 DevTools（port %d）' % self.port)
        target = None
        for _ in range(50):
            pages = [t for t in cdp.list_targets(self.port) if t.get('type') == 'page']
            if pages:
                target = pages[0]
                break
            time.sleep(0.2)
        if not target:
            raise RuntimeError('Chrome 沒有開出任何 page target')
        self.session = cdp.CDP(target.get('webSocketDebuggerUrl'))
        # 這台 Chrome 是測試專用的，enable 這兩個 domain 才收得到例外／console 錯誤
        # （正式流程走真 GBF 頁面時絕對不會 enable，見 README 的反偵測說明）。
        self.session.send('Runtime.enable')
        self.session.send('Log.enable')
        self.session.send('Page.navigate', {'url': url})

    def ev(self, expression, default=None):
        try:
            value = self.session.evaluate(expression)
        except Exception as e:
            print('       （JS 執行失敗：%r）' % (e,))
            return default
        return default if value is None else value

    def wait_for(self, expression, timeout=15.0, poll=0.2):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.ev(expression):
                return True
            time.sleep(poll)
        return False

    def click_tab(self, name):
        # 注意：json.dumps() 產生的是「雙引號」字串，要塞進 JS 的雙引號字串
        # 一定要整段 json.dumps（不然會變成 SyntaxError: missing )）。
        selector = '#tabs [data-tab="%s"]' % name
        self.ev('document.querySelector(%s).click()' % json.dumps(selector))
        self.wait_for('!document.getElementById("panel-%s").hidden' % name, timeout=5)
        time.sleep(0.25)

    def screenshot(self, path):
        result = self.session.send('Page.captureScreenshot', {'format': 'png'},
                                   timeout=20)
        data = result.get('data')
        if not data:
            return None
        import base64
        raw = base64.b64decode(data)
        with open(path, 'wb') as f:
            f.write(raw)
        return len(raw)

    def errors(self):
        """收集這個頁面發生的 JS 例外與 console error。"""
        out = []
        for msg in self.session.events('Runtime.exceptionThrown'):
            details = (msg.get('params') or {}).get('exceptionDetails') or {}
            text = details.get('text') or ''
            desc = ((details.get('exception') or {}).get('description') or '')
            out.append(('%s %s' % (text, desc)).strip()[:200])
        for msg in self.session.events('Log.entryAdded'):
            entry = (msg.get('params') or {}).get('entry') or {}
            if entry.get('level') in ('error',):
                out.append(str(entry.get('text'))[:200])
        return out

    def close(self):
        try:
            if self.session:
                self.session.close()
        except Exception:
            pass
        try:
            cdp.kill_launched_chrome()
        except Exception:
            pass
        shutil.rmtree(self.profile, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description='GBF 控制台的真 Chrome 整合測試')
    parser.add_argument('--headed', action='store_true', help='開真視窗（放到螢幕外）')
    parser.add_argument('--shots', action='store_true', help='把四個分頁截圖存下來')
    parser.add_argument('--shots-dir', help='截圖目錄（預設系統 temp）')
    args = parser.parse_args()

    print('GBF 控制台 —— 真 Chrome 整合測試')
    print('=' * 68)

    server = ConsoleServer()
    browser = None
    shots = None
    if args.shots or args.shots_dir:
        shots = args.shots_dir or os.path.join(tempfile.gettempdir(), 'gbf-console-shots')
        os.makedirs(shots, exist_ok=True)
        print('截圖會存到：%s' % shots)
    try:
        print('控制台伺服器：%s' % server.url)
        browser = Browser(server.url, headed=args.headed)
        print('已開啟 headless Chrome（port %d）' % browser.port)
        print('-' * 68)

        # ---- 頁面載入 ----
        loaded = browser.wait_for('document.readyState === "complete" && !!document.title')
        check('页面載入完成', loaded)
        check('標題正確', browser.ev('document.title') == 'GBF 控制台',
              repr(browser.ev('document.title')))
        check('四個分頁籤都在', browser.ev(
            'document.querySelectorAll("#tabs .tab").length') == 4)
        check('預設停在「控制」頁', not browser.ev(
            'document.getElementById("panel-control").hidden'))
        check('沒有 token 提示（gate 是隱藏的）', browser.ev(
            'document.getElementById("gate").hidden'))

        # ---- SSE 真的連上 ----
        connected = browser.wait_for(
            '(document.getElementById("tb-conn-text")||{}).textContent.indexOf("已連線") >= 0',
            timeout=20)
        check('SSE 顯示已連線', connected,
              repr(browser.ev('document.getElementById("tb-conn-text").textContent')))
        check('狀態列有伺服器運作時間', bool(browser.ev(
            'document.getElementById("tb-uptime").textContent')))
        check('階段顯示「閒置」', '閒置' in (browser.ev(
            'document.getElementById("tb-phase").textContent') or ''))

        # ---- 閒置時的按鈕狀態 ----
        check('閒置時「開始」可以按', browser.ev(
            '!document.getElementById("btn-start").disabled'))
        check('閒置時「安全停止」停用', browser.ev(
            'document.getElementById("btn-stop-safe").disabled'))
        check('閒置時「立即停止」停用', browser.ev(
            'document.getElementById("btn-stop-now").disabled'))
        check('閒置時「暫停」停用', browser.ev(
            'document.getElementById("btn-pause").disabled'))
        check('閒置時單次流程按鈕可以按', browser.ev(
            '!document.getElementById("btn-one-cycle").disabled'))
        check('閒置時循環流程按鈕可以按', browser.ev(
            '!document.getElementById("btn-one-cycle-loop").disabled'))
        check('停止現場卡片是隱藏的', browser.ev(
            'document.getElementById("stop-card").hidden'))

        # ---- 日誌：後端 emit -> SSE -> 頁面 ----
        browser.click_tab('log')
        marker = 'LIVE_TEST_%d' % int(time.time())
        gbf_runtime.RT.emit(marker + ' 這是整合測試的訊息')
        got = browser.wait_for(
            'document.getElementById("log-view").textContent.indexOf(%s) >= 0'
            % json.dumps(marker), timeout=15)
        check('SSE 把新日誌即時推到日誌頁', got)
        check('日誌頁有行數統計', bool(browser.ev(
            'document.getElementById("log-stats").textContent').replace('—', '').strip()))
        check('日誌行有級別 class（可由 CSS 上色）', browser.ev(
            'document.querySelectorAll("#log-view .log-line, #log-view .line, '
            '#log-view [class*=log]").length') > 0)
        if shots:
            browser.screenshot(os.path.join(shots, 'log.png'))

        # ---- 設定：schema 驅動的表單 ----
        browser.click_tab('config')
        # 表單是非同步抓 /api/config 之後才畫的，所以要等
        selector_count = ('document.querySelectorAll("#cfg-form input, '
                          '#cfg-form select, #cfg-form textarea").length')
        want = len(server_schema())
        browser.wait_for('%s >= %d' % (selector_count, want), timeout=15)
        fields = browser.ev(selector_count) or 0
        check('設定頁渲染出所有欄位（≥ %d 個控件）' % want, fields >= want,
              '實際 %s 個' % fields)
        check('進階欄位收在折疊區', browser.ev(
            'document.querySelectorAll("#cfg-form details").length') > 0)
        check('設定頁顯示設定檔路徑', 'config.json' in (browser.ev(
            'document.getElementById("cfg-status").textContent') or ''))
        check('設定頁有「後備列表網址」（全新使用者不會原地空轉的關鍵）',
              '後備列表網址' in (browser.ev(
                  'document.getElementById("cfg-form").textContent') or ''))
        if shots:
            browser.screenshot(os.path.join(shots, 'config.png'))

        # ---- 說明頁 ----
        browser.click_tab('help')
        check('說明頁有內容', browser.ev(
            'document.querySelectorAll("#panel-help li").length') > 5)
        if shots:
            browser.screenshot(os.path.join(shots, 'help.png'))

        # ---- 回控制頁：後端狀態會反映到前端 ----
        browser.click_tab('control')
        gbf_runtime.RT.session_start({'max_battles': 3})
        gbf_runtime.RT.set_phase('battle')
        gbf_runtime.RT.stats(battles_done=7, turn='4', polls_last=48,
                             text_reads_last=12, anim_skips_last=1)
        gbf_runtime.RT.set_chrome(port=51234, connected=True,
                                  url='https://game.granbluefantasy.jp/#quest/assist',
                                  title='グランブルーファンタジー')
        ok = browser.wait_for(
            'document.getElementById("st-battles").textContent.indexOf("7") >= 0',
            timeout=10)
        check('後端數字即時反映到前端（已打 7 場）', ok,
              repr(browser.ev('document.getElementById("st-battles").textContent')))
        check('階段顯示「戰鬥中」', '戰鬥中' in (browser.ev(
            'document.getElementById("st-phase").textContent') or ''))
        check('輪詢次數顯示 48', '48' in (browser.ev(
            'document.getElementById("st-polls").textContent') or ''))
        check('回合顯示 4', '4' in (browser.ev(
            'document.getElementById("st-turn").textContent') or ''))
        check('Chrome port 顯示 51234', '51234' in (browser.ev(
            'document.getElementById("st-chrome-port").textContent') or ''))
        check('執行中「開始」變成停用', browser.ev(
            'document.getElementById("btn-start").disabled'))
        check('執行中「安全停止」可以按', browser.ev(
            '!document.getElementById("btn-stop-safe").disabled'))
        check('執行中單次流程按鈕停用', browser.ev(
            'document.getElementById("btn-one-cycle").disabled'))
        check('執行中循環流程按鈕停用', browser.ev(
            'document.getElementById("btn-one-cycle-loop").disabled'))
        if shots:
            browser.screenshot(os.path.join(shots, 'control.png'))

        # ---- 休息倒數 ----
        gbf_runtime.RT.set_phase('rest')
        gbf_runtime.RT.begin_rest(175.0, until=time.time() + 95.0)
        gbf_runtime.RT.tick_rest(95.0)
        ok = browser.wait_for(
            'document.getElementById("st-rest").textContent.indexOf("01:") >= 0',
            timeout=10)
        check('休息倒數以 mm:ss 顯示', ok,
              repr(browser.ev('document.getElementById("st-rest").textContent')))
        gbf_runtime.RT.end_rest()

        # ---- 未知階段不會讓前端爆掉 ----
        gbf_runtime.RT.set_phase('完全沒見過的階段')
        ok = browser.wait_for(
            'document.getElementById("st-phase").textContent.indexOf("完全沒見過") >= 0',
            timeout=10)
        check('未知階段照樣顯示（fallback 不爆）', ok)
        gbf_runtime.RT.session_finish('整合測試結束', phase='idle')

        # ---- 啟動表單：新的「列表 URL」欄位與前端驗證 ----
        # 把 fetch 換成假的，這樣按「開始」只會記錄 payload，不會真的去開 Chrome。
        browser.ev('''
          window.__origFetch = window.fetch;
          window.__sent = [];
          window.fetch = function (url, opt) {
            window.__sent.push({url: String(url), body: (opt && opt.body) || null});
            return Promise.resolve(new Response(JSON.stringify({ok: true, started_at: 0}),
              {status: 200, headers: {'Content-Type': 'application/json'}}));
          };
          true;
        ''')
        check('啟動表單有「列表 URL」欄位', browser.ev('!!document.getElementById("opt-list-url")'))
        check('救援設定下拉預設為 1', browser.ev(
            'document.getElementById("opt-assist-preset").value') == '1',
            repr(browser.ev('document.getElementById("opt-assist-preset").value')))
        check('單次流程網址欄位預設為指定關卡', browser.ev(
            'document.getElementById("one-cycle-url").value') ==
              'https://game.granbluefantasy.jp/#quest/supporter/104061/3',
              repr(browser.ev('document.getElementById("one-cycle-url").value')))
        browser.ev('document.getElementById("opt-assist-preset").value = "3"')
        # 前面把 RT 設成「執行中」，前端要等 SSE 把 running=false 推過來才會啟用按鈕
        check('停止後「開始」重新啟用', browser.wait_for(
            '!document.getElementById("btn-start").disabled', timeout=10),
            'disabled=%s' % browser.ev('document.getElementById("btn-start").disabled'))

        bad = 'not-a-url'
        browser.ev('document.getElementById("opt-list-url").value = %s' % json.dumps(bad))
        browser.ev('document.getElementById("btn-start").click()')
        time.sleep(0.4)
        check('列表 URL 填錯時前端會先擋下來（不送出請求）',
              browser.ev('window.__sent.length') == 0,
              '竟然送了 %s 個請求' % browser.ev('window.__sent.length'))
        check('而且會顯示中文錯誤訊息', '列表 URL' in (browser.ev(
            'document.getElementById("control-msg").textContent') or ''))

        good = 'https://game.granbluefantasy.jp/#quest/assist'
        browser.ev('document.getElementById("opt-list-url").value = %s' % json.dumps(good))
        browser.ev('document.getElementById("btn-start").click()')
        time.sleep(0.6)
        payload = browser.ev(
            'window.__sent.length ? JSON.parse(window.__sent[0].body).list_url : null')
        check('填對時 list_url 會跟著 POST /api/start 送出去', payload == good, repr(payload))
        preset_payload = browser.ev(
            'window.__sent.length ? JSON.parse(window.__sent[0].body).assist_preset : null')
        check('救援設定 3 會跟著 POST /api/start 送出去', preset_payload == 3,
              repr(preset_payload))
        check('start 的 payload 也帶了其他選項',
              browser.ev('window.__sent.length ? '
                         'Object.keys(JSON.parse(window.__sent[0].body)).length : 0') >= 7,
              repr(browser.ev('window.__sent.length ? '
                              'JSON.parse(window.__sent[0].body) : null')))
        custom_url = 'https://game.granbluefantasy.jp/#quest/supporter/123456/2'
        browser.ev('document.getElementById("one-cycle-url").value = %s' % json.dumps(custom_url))
        browser.wait_for('!document.getElementById("btn-one-cycle").disabled', timeout=10)
        browser.ev('window.__sent = []; document.getElementById("btn-one-cycle").click(); true;')
        time.sleep(0.4)
        check('單次流程按鈕會 POST /api/one_cycle',
              browser.ev('window.__sent.length ? '
                         'window.__sent[0].url.indexOf("/api/one_cycle") >= 0 : false'),
              repr(browser.ev('window.__sent.map(function (x) { return x.url; })')))
        check('單次流程按鈕送出 loop=false 與自訂網址（不沿用控制頁選項）',
              browser.ev('window.__sent.length ? '
                         '(function (b) { return b.loop === false && b.url === %s; })'
                         '(JSON.parse(window.__sent[0].body)) : false' % json.dumps(custom_url)),
              repr(browser.ev('window.__sent.length ? window.__sent[0].body : null')))
        browser.wait_for('!document.getElementById("btn-one-cycle-loop").disabled', timeout=10)
        browser.ev('document.getElementById("btn-one-cycle-loop").click(); true;')
        time.sleep(0.4)
        check('循環流程按鈕送出 /api/one_cycle、loop=true 與自訂網址',
              browser.ev('window.__sent.some(function (x) { '
                         'return x.url.indexOf("/api/one_cycle") >= 0 && x.body && '
                         'JSON.parse(x.body).loop === true && '
                         'JSON.parse(x.body).url === %s; })' % json.dumps(custom_url)),
              repr(browser.ev('window.__sent.map(function (x) { return [x.url, x.body]; })')))
        browser.ev('window.fetch = window.__origFetch; document.getElementById("opt-list-url").value = "";'
                   ' document.getElementById("opt-assist-preset").value = "1"; true;')

        # ---- 控制頁執行選項：重新整理後要從 localStorage 還原 ----
        browser.ev('document.getElementById("opt-list-url").value = %s' % json.dumps(good))
        browser.ev('''
          document.getElementById("opt-assist-preset").value = "4";
          document.getElementById("opt-notify").checked = true;
          document.getElementById("opt-skip-cutin").checked = false;
          document.getElementById("opt-max-battles").value = "7";
          document.getElementById("opt-notify").dispatchEvent(
            new Event("change", {bubbles: true}));
          window.__gbfPersistMarker = 1;
          true;
        ''')
        check('控制頁選項已寫入 localStorage', browser.ev(
            '!!localStorage.getItem("gbf_start_options_v1")'))
        browser.session.send('Page.reload', {})
        reloaded = browser.wait_for(
            'document.readyState === "complete" && window.__gbfPersistMarker === undefined',
            timeout=15)
        check('重新整理後頁面重新載入完成', reloaded)
        check('重新整理後救援設定 4、列表 URL 與自訂流程網址被記住', browser.ev(
            'document.getElementById("opt-assist-preset").value === "4" && '
            'document.getElementById("opt-list-url").value === %s && '
            'document.getElementById("one-cycle-url").value === %s'
            % (json.dumps(good), json.dumps(custom_url))),
            repr(browser.ev('({preset: document.getElementById("opt-assist-preset").value, '
                            'url: document.getElementById("opt-list-url").value, '
                            'cycle: document.getElementById("one-cycle-url").value})')))
        check('重新整理後勾選項與最多場數被記住', browser.ev(
            '!document.getElementById("opt-skip-cutin").checked && '
            'document.getElementById("opt-notify").checked && '
            '!document.getElementById("opt-dry").checked && '
            'document.getElementById("opt-max-battles").value === "7"'),
            repr(browser.ev('({skip: document.getElementById("opt-skip-cutin").checked, '
                            'notify: document.getElementById("opt-notify").checked, '
                            'max: document.getElementById("opt-max-battles").value})')))

        # ---- 前端 console 不該有錯誤 ----
        errors = browser.errors()
        check('頁面沒有任何 JS 例外或 console error', not errors, '; '.join(errors[:3]))

    except Exception as e:
        import traceback
        traceback.print_exc()
        check('整合測試沒有中途壞掉：%r' % (e,), False)
    finally:
        if browser:
            try:
                browser.close()
            except Exception:
                pass
        server.stop()

    print('=' * 68)
    passed = sum(1 for c in CHECKS if c)
    print('%d/%d 項通過' % (passed, len(CHECKS)))
    if shots:
        print('截圖：%s' % shots)
    return 0 if passed == len(CHECKS) and CHECKS else 1


def server_schema():
    """設定頁應該渲染幾個欄位（＝schema 的長度）。"""
    import gbf_config
    return gbf_config.SCHEMA


if __name__ == '__main__':
    sys.exit(main())
