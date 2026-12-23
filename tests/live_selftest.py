# -*- coding: utf-8 -*-
"""真實 Chrome 整合測試（唔會碰你嘅遊戲、唔會碰你嘅 Chrome profile）。

開一個 `--headless=new` 嘅 Chrome（獨立 temp profile、本地 file:// 測試頁），
驗證成條 CDP 鏈真係行得通：

    handshake -> /json/list 搵 target -> Runtime.evaluate -> Page.captureScreenshot
    -> Input.dispatchMouseEvent（事件一定要 isTrusted:true）-> gbf_cdp 實際函數

用法：
    python tests/live_selftest.py

會 print 每一項檢查結果，最後 exit code 0 = 全部過。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cdp          # noqa: E402
import gbf_cdp as g  # noqa: E402

PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<title>GBF CDP selftest グランブルーファンタジー</title>
<style>
  body { margin:0; background:#101418; color:#eee; font:14px sans-serif; }
  #btn { position:absolute; left:200px; top:300px; width:200px; height:80px; background:#2a4; }
  #go  { position:absolute; left:200px; top:600px; width:220px; height:60px; }
  #list{ position:absolute; left:0;    top:700px; width:400px; height:240px; overflow-y:auto;
         background:#1b2129; }
  .row { height:78px; border-bottom:1px solid #333; padding:6px; }
  #countdown { position:absolute; left:460px; top:520px; }
  #ticks { position:absolute; left:600px; top:20px; font:40px monospace; color:#fff;
           background:#000; }
</style></head>
<body>
<div id="btn">TARGET</div>
<button id="go">救援依頼一覧へ</button>
<div id="countdown">00:27:07</div>
<div id="ticks">ticks 0</div>
<div id="list"></div>
<script>
  window.__events = [];
  for (const t of ['mousemove', 'mousedown', 'mouseup', 'click']) {
    document.addEventListener(t, function (e) {
      window.__events.push({type: e.type, trusted: e.isTrusted,
                            x: Math.round(e.clientX), y: Math.round(e.clientY),
                            button: e.button, buttons: e.buttons});
    }, true);
  }
  const list = document.getElementById('list');
  for (let i = 0; i < 40; i++) {
    const d = document.createElement('div');
    d.className = 'row';
    d.textContent = 'row ' + i;
    list.appendChild(d);
  }
  window.__ticks = 0;
  window.__raf = 0;
  setInterval(function () {
    window.__ticks++;
    document.getElementById('ticks').textContent = 'ticks ' + window.__ticks;
  }, 100);
  (function loop() { window.__raf++; requestAnimationFrame(loop); })();
  window.__ready = true;
</script>
</body></html>
"""

CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append((name, bool(ok), detail))
    print('%s %s%s' % ('[PASS]' if ok else '[FAIL]', name, ('  <- %s' % detail) if detail else ''))
    return bool(ok)


def main():
    chrome = cdp.find_chrome()
    if not chrome:
        print('搵唔到 chrome.exe，跳過（用 --chrome 指路）')
        return 2
    print('chrome:', chrome)

    workdir = tempfile.mkdtemp(prefix='gbf-cdp-selftest-')
    page_path = os.path.join(workdir, 'granbluefantasy.html')   # URL 要含 marker
    with open(page_path, 'w', encoding='utf-8') as f:
        f.write(PAGE)
    page_url = 'file:///' + page_path.replace('\\', '/')
    profile = os.path.join(workdir, 'profile')

    port = cdp.free_port()
    print('debug port:', port)
    headed = '--headed' in sys.argv
    if headed:
        # 真視窗，但擺喺螢幕外：唔會搶焦點，但又真係一條 headed 嘅 render pipeline
        print('模式: headed（--window-position=-4000,-4000，唔會係前景）')
        extra = ('--window-size=1200,800', '--window-position=-4000,-4000')
    else:
        print('模式: headless=new（唔會開任何窗）')
        extra = ('--headless=new', '--window-size=1200,800', '--disable-gpu')
    proc = cdp.launch_chrome(port, profile, url=page_url, chrome=chrome, extra=extra)
    session = None
    try:
        if not check('Chrome 帶 debug port 起得成', cdp.wait_debug_port(port, timeout=60),
                     'port %d' % port):
            return 1

        version = cdp.http_json(port, '/json/version')
        check('/json/version 有 webSocketDebuggerUrl', bool(version.get('webSocketDebuggerUrl')),
              version.get('Browser'))

        target = cdp.find_gbf_target(port, g.CFG['url_marker'], g.CFG['title_markers'])
        check('/json/list 搵到目標分頁', target is not None)
        if not target:
            return 1
        print('       url: %s' % target.get('url'))
        print('       title: %s' % target.get('title'))

        session = cdp.CDP(target['webSocketDebuggerUrl'])
        # 真係用 gbf_cdp 自己嘅函數／全域狀態（唔係另寫一套測試邏輯）
        g.TAB = session
        g.PORT = port
        g.TARGET_ID = target.get('id')
        g._VP[0] = None

        for _ in range(100):
            if session.evaluate('window.__ready === true'):
                break
            time.sleep(0.1)
        check('Runtime.evaluate 讀到頁面狀態', session.evaluate('window.__ready === true'))

        check('gbf_cdp.is_gbf_page() 認得呢個分頁', g.is_gbf_page())

        txt = g.read_text()
        check('gbf_cdp.read_text() 攞到 innerText', 'TARGET' in txt and '救援依頼一覧へ' in txt,
              repr(txt[:40]))

        rows = g.read_layout()
        check('gbf_cdp.read_layout() 搵到倒數文字同座標',
              any(label == '00:27:07' and abs(top - 520) <= 3 for top, label in rows), str(rows))

        shot = g.screenshot()
        check('gbf_cdp.screenshot() 截到圖', shot.size[0] > 100 and shot.size[1] > 100,
              str(shot.size))

        vw, vh = g.viewport()
        check('gbf_cdp.viewport() 攞到 viewport 大細', vw >= 1000 and vh >= 600,
              '%dx%d' % (vw, vh))
        check('截圖大細同 viewport 一致（所以圖上 pixel == click 座標）',
              shot.size == (vw, vh), '%s vs %s' % (shot.size, (vw, vh)))

        # ---- 最重要：CDP 派嘅滑鼠事件係唔係 isTrusted 真事件 ----
        session.evaluate('window.__events = []')
        check('gbf_cdp.click_viewport() 送到', g.click_viewport(300, 340))
        time.sleep(0.4)
        events = session.evaluate('window.__events') or []
        types = [e['type'] for e in events]
        check('事件序列係 move -> down -> up -> click',
              types[-4:] == ['mousemove', 'mousedown', 'mouseup', 'click'], str(types))
        check('所有事件都係 isTrusted:true（唔係合成事件）',
              bool(events) and all(e['trusted'] for e in events))
        down = [e for e in events if e['type'] == 'mousedown']
        up = [e for e in events if e['type'] == 'mouseup']
        check('落點同要求一致（±4px 抖動內）',
              bool(down) and abs(down[-1]['x'] - 300) <= 4 and abs(down[-1]['y'] - 340) <= 4,
              str(down[-1:] + up[-1:]))
        check('mousedown 帶住 buttons=1／button=0(left)',
              bool(down) and down[-1]['buttons'] == 1 and down[-1]['button'] == 0,
              str(down[-1:]))
        check('mouseup 帶住 buttons=0',
              bool(up) and up[-1]['buttons'] == 0 and up[-1]['button'] == 0, str(up[-1:]))

        # ---- 視窗座標 -> viewport 座標轉換（page_top）----
        session.evaluate('window.__events = []')
        g.click(300, 450)          # 450 - page_top(110) = 340
        time.sleep(0.4)
        events = session.evaluate('window.__events') or []
        check('gbf_cdp.click() 有做 page_top 轉換',
              bool(events) and abs(events[-1]['y'] - 340) <= 4,
              str(events[-1:] if events else None))

        # ---- 用文字搵掣再撳 ----
        session.evaluate('window.__events = []')
        check('gbf_cdp.click_text() 搵到「救援依頼一覧へ」', g.click_text('救援依頼一覧へ'))
        time.sleep(0.4)
        events = session.evaluate('window.__events') or []
        check('click_text 真係撳到嗰個掣（x≈310, y≈630）',
              bool(events) and abs(events[-1]['x'] - 310) <= 12 and abs(events[-1]['y'] - 630) <= 12,
              str(events[-1:] if events else None))

        # ---- 捲動 ----
        moved = g.scroll_down()
        time.sleep(0.2)
        top_after = session.evaluate('document.getElementById("list").scrollTop')
        check('gbf_cdp.scroll_down() 捲得動列表', moved and top_after > 0,
              'scrollTop=%s' % top_after)
        g.scroll_top()
        time.sleep(0.2)
        check('gbf_cdp.scroll_top() 捲返頂',
              session.evaluate('document.getElementById("list").scrollTop') == 0)

        # ---- reload ----
        check('gbf_cdp.reload() 送得出 Page.reload', bool(g.reload('selftest')))
        time.sleep(2.0)
        for _ in range(100):
            if session.evaluate('document.readyState') == 'complete':
                break
            time.sleep(0.1)
        check('reload 之後頁面仲連住',
              session.evaluate('location.href').endswith('granbluefantasy.html'))

        check('CAPTCHA 偵測唔會誤報', not g.captcha_present(g.read_text()))

        # ---- 最關鍵：chrome 唔喺前景／被遮住時，畫面仲有冇更新？----
        # 呢個就係「邊掛邊用部機」嘅前提：renderer 被節流就會停格。
        ticks0 = session.evaluate('window.__ticks') or 0
        raf0 = session.evaluate('window.__raf') or 0
        shot_a = g.screenshot()
        time.sleep(2.0)
        ticks1 = session.evaluate('window.__ticks') or 0
        raf1 = session.evaluate('window.__raf') or 0
        shot_b = g.screenshot()
        check('setInterval 冇被節流（2 秒 ≥10 次）', ticks1 - ticks0 >= 10,
              '%d -> %d' % (ticks0, ticks1))
        check('requestAnimationFrame 仲跑緊（2 秒 ≥20 格）', raf1 - raf0 >= 20,
              '%d -> %d' % (raf0, raf1))
        check('兩次截圖內容唔同（畫面真係喺度變）',
              shot_a.tobytes() != shot_b.tobytes(),
              '%d bytes vs %d bytes' % (len(shot_a.tobytes()), len(shot_b.tobytes())))
        focused = session.evaluate('document.hasFocus()')
        visible = session.evaluate('document.visibilityState')
        print('       document.hasFocus()=%s visibilityState=%s' % (focused, visible))
        if headed:
            check('分頁仍然 visible（唔係 hidden 被凍結）', visible == 'visible', repr(visible))
            # 參考數據（唔做 pass/fail）：視窗被縮到最細時 renderer 仲會唔會行
            try:
                wid = session.send('Browser.getWindowForTarget',
                                   {'targetId': target['id']})['windowId']
                session.send('Browser.setWindowBounds',
                             {'windowId': wid, 'bounds': {'windowState': 'minimized'}})
                t0 = session.evaluate('window.__ticks') or 0
                r0 = session.evaluate('window.__raf') or 0
                time.sleep(2.0)
                t1 = session.evaluate('window.__ticks') or 0
                r1 = session.evaluate('window.__raf') or 0
                print('       [參考] 最小化 2 秒後：ticks +%d、rAF +%d （0 就代表停咗 render）'
                      % (t1 - t0, r1 - r0))
                session.send('Browser.setWindowBounds',
                             {'windowId': wid, 'bounds': {'windowState': 'normal'}})
            except Exception as e:
                print('       [參考] 最小化測試做唔到：%r' % (e,))
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        try:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        except Exception:
            pass
        shutil.rmtree(workdir, ignore_errors=True)

    failed = [c for c in CHECKS if not c[1]]
    print('\n%d/%d 項通過' % (len(CHECKS) - len(failed), len(CHECKS)))
    for name, _, detail in failed:
        print('  FAIL: %s %s' % (name, detail))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
