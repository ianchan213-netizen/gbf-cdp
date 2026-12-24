# -*- coding: utf-8 -*-
"""真實 Chrome 驗證：PROBE_JS 的語法與行為（以及驗證頁偵測）。

為什麼需要這個：本機沒有 node／deno，PROBE_JS 是「字串組出來的 JavaScript」，
純 Python 的離線測試沒辦法證明它是合法 JS，也證明不了它在真 DOM 上的行為。
這支腳本開一個 `--headless=new` 的 Chrome（獨立 temp profile、本地 file:// 頁），
用真的 `gbf_cdp.battle_state()` 去打它。

用法：
    python tests/live_probe.py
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
<title>GBF probe selftest グランブルーファンタジー</title>
<style>
  body { margin:0; }
  #turn { position:absolute; left:10px; top:10px; }
  .btn-auto { position:absolute; left:100px; top:400px; width:160px; height:60px; }
  .btn-usual-ok { position:absolute; left:100px; top:200px; width:120px; height:50px;
                  display:none; }
</style></head>
<body>
<div id="js-turn-num-count"><div class="num-info1"></div></div>
<div class="btn-auto">FULL</div>
<button class="btn-usual-ok">OK</button>

<!-- R1 誘餌 A：同一段文字，一個看得到、一個 opacity:0（舊版會挑面積最小的那個） -->
<button id="real-btn" style="position:absolute;left:100px;top:120px;width:200px;height:60px;">抓我</button>
<button id="decoy-btn" style="position:absolute;left:600px;top:120px;width:6px;height:6px;opacity:0;">抓我</button>

<!-- R1 誘餌 B：真的按鈕被兄弟節點蓋住 -->
<button id="covered" style="position:absolute;left:900px;top:200px;width:140px;height:50px;">蓋住</button>
<div id="cover" style="position:absolute;left:890px;top:190px;width:160px;height:70px;background:#222;"></div>

<!-- R1 誘餌 C：躲在 aria-hidden 子樹裡 -->
<div aria-hidden="true">
  <button id="aria-btn" style="position:absolute;left:900px;top:300px;width:120px;height:40px;">隱藏</button>
</div>

<!-- 卡片列表：故意放在畫面外（要靠捲動才進得來），而且含一張透明誘餌卡片 -->
<div id="cards" style="position:absolute;left:0;top:900px;width:400px;height:200px;overflow-y:auto;background:#111;"></div>

<!-- 招式 cut-in：實測 GBF 是 div.prt-cutin > div.txt-cutin-party，而且是出現時才插進 DOM -->
<div id="cutin-host"></div>

<!-- 救援設定分頁：選中的分頁有 on class，點另一頁會切換 -->
<div id="assist-presets" style="position:absolute;left:800px;top:500px;">
  <button type="button" class="btn-search-switch slot1 on" style="width:100px;height:38px;">設定1</button>
  <button type="button" class="btn-search-switch slot2" style="width:100px;height:38px;">設定2</button>
  <button type="button" class="btn-search-switch slot3" style="width:100px;height:38px;">設定3</button>
  <button type="button" class="btn-search-switch slot4" style="width:100px;height:38px;">設定4</button>
</div>
<script>
  window.__events = [];
  for (const t of ['mousemove', 'mousedown', 'mouseup', 'click']) {
    document.addEventListener(t, function (e) {
      window.__events.push({type: e.type, trusted: e.isTrusted,
                            x: Math.round(e.clientX), y: Math.round(e.clientY),
                            button: e.button, buttons: e.buttons});
    }, true);
  }
  window.__setTurn = function (n) {
    document.querySelector('#js-turn-num-count').innerHTML =
      '<div class="num-info' + n + '"></div>';
  };
  window.__showOk = function () {
    document.querySelector('.btn-usual-ok').style.display = 'block';
  };
  window.__addCaptchaFrame = function () {
    var f = document.createElement('iframe');
    f.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js';
    document.body.appendChild(f);
  };
  window.__addCaptchaMark = function () {
    var d = document.createElement('div');
    d.className = 'g-recaptcha';
    document.body.appendChild(d);
  };
  for (const b of document.querySelectorAll('.btn-search-switch')) {
    b.addEventListener('click', function () {
      document.querySelectorAll('.btn-search-switch').forEach(function (x) {
        x.classList.remove('on');
      });
      b.classList.add('on');
    });
  }
  window.__ready = true;

  window.__showCutin = function (name) {
    document.getElementById('cutin-host').innerHTML =
      '<div class="prt-cutin"><div class="txt-cutin-party">' + name + '</div></div>';
  };
  window.__hideCutin = function () {
    document.getElementById('cutin-host').innerHTML = '';
  };

  (function () {
    const box = document.getElementById('cards');
    function card(opacity, count, hp) {
      const d = document.createElement('div');
      d.className = 'btn-multi-raid';
      d.style.height = '78px';
      d.style.opacity = String(opacity);
      d.innerHTML =
        '<div class="txt-raid-name">シエテＨＬ</div>' +
        '<div class="prt-raid-gauge"><div class="prt-raid-gauge-inner" style="width:' +
          hp + '%"></div></div>' +
        '<div class="prt-flees-in">' + count + '/6</div>' +
        '<div class="prt-remaining-time">00:30:00</div>';
      box.appendChild(d);
    }
    card(1, 3, 80);   // 正常候選
    card(0, 1, 95);   // 透明誘餌：1/6 且 95%，is_priority_candidate 會優先選它
  })();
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
        print('找不到 chrome.exe，跳過（用 --chrome 指定路徑）')
        return 2
    print('chrome:', chrome)

    workdir = tempfile.mkdtemp(prefix='gbf-probe-selftest-')
    page_path = os.path.join(workdir, 'granbluefantasy.html')
    with open(page_path, 'w', encoding='utf-8') as f:
        f.write(PAGE)
    page_url = 'file:///' + page_path.replace('\\', '/')
    profile = os.path.join(workdir, 'profile')

    port = cdp.free_port()
    print('debug port:', port)
    proc = cdp.launch_chrome(port, profile, url=page_url, chrome=chrome,
                             extra=('--headless=new', '--window-size=1200,800', '--disable-gpu'))
    session = None
    try:
        if not check('Chrome 帶 debug port 啟動成功（含 --remote-debugging-address）',
                     cdp.wait_debug_port(port, timeout=60), 'port %d' % port):
            return 1

        target = cdp.find_gbf_target(port, g.CFG['url_marker'], g.CFG['title_markers'])
        check('/json/list 找到目標分頁', target is not None)
        if not target:
            return 1

        session = cdp.CDP(target['webSocketDebuggerUrl'])
        g.TAB = session
        g.PORT = port
        g.TARGET_ID = target.get('id')
        g._VP[0] = None

        for _ in range(100):
            if session.evaluate('window.__ready === true'):
                break
            time.sleep(0.1)

        # ---- 最基本：PROBE_JS 是合法 JS 嗎？執行得起來嗎？----
        st = g.battle_state()
        check('PROBE_JS 執行成功（不是 JS 語法錯誤）', st != {} and 'turn' in st, repr(st)[:160])

        # ---- 各欄位行為 ----
        check('讀到回合數 num-info1 -> turn="1"', st.get('turn') == '1', repr(st.get('turn')))
        check('.btn-auto 可見 -> ready=True', st.get('ready') is True, repr(st.get('ready')))
        check('.btn-usual-ok 隱藏 -> dialog=False', st.get('dialog') is False,
              repr(st.get('dialog')))
        check('網址不含 result_multi -> result=False', st.get('result') is False,
              repr(st.get('result')))
        check('沒有 iframe -> frames 是空陣列', st.get('frames') == [], repr(st.get('frames')))
        check('沒有驗證節點 -> marks 是空陣列', st.get('marks') == [], repr(st.get('marks')))
        check('沒有 cut-in -> cutin 是空字串', st.get('cutin') == '', repr(st.get('cutin')))

        # ---- 長動畫偵測（預設開啟）----
        session.evaluate('window.__showCutin("ケーニヒ・ベシュテレン")')
        cutin = g.battle_state().get('cutin') or ''
        check('預設（開啟）probe 抓到 cut-in 文字', 'ケーニヒ・ベシュテレン' in cutin,
              repr(cutin))
        check('find_anim_marker 認得這個 cut-in',
              g.find_anim_marker(cutin) == 'ケーニヒ・ベシュテレン')
        check('anim_skip_reason 會叫我們 reload',
              'ケーニヒ・ベシュテレン' in (g.anim_skip_reason(cutin, 0, 1.0, False) or ''),
              repr(g.anim_skip_reason(cutin, 0, 1.0, False)))
        g.SKIP_CUTIN = False
        try:
            check('--no-skip-cutin 時 probe 不再回報 cut-in（省掉每輪一次查詢）',
                  g.battle_state().get('cutin') == '', repr(g.battle_state().get('cutin')))
        finally:
            g.SKIP_CUTIN = True
        session.evaluate('window.__hideCutin()')
        check('cut-in 消失後就不再觸發',
              g.find_anim_marker(g.battle_state().get('cutin')) is None)

        # ---- 回合變化 ----
        session.evaluate('window.__setTurn(7)')
        check('回合改變後 probe 跟著變', g.battle_state().get('turn') == '7',
              repr(g.battle_state().get('turn')))

        # ---- 彈窗 -> dialog=True（只有這時候才值得做 innerText）----
        session.evaluate('window.__showOk()')
        check('.btn-usual-ok 顯示 -> dialog=True', g.battle_state().get('dialog') is True,
              repr(g.battle_state().get('dialog')))

        # ---- 結算頁 ----
        session.evaluate('location.hash = "#result_multi/123"')
        time.sleep(0.2)
        check('網址有 result_multi -> result=True', g.battle_state().get('result') is True,
              repr(g.battle_state().get('result')))
        session.evaluate('location.hash = ""')
        time.sleep(0.2)

        # ---- 驗證頁偵測：iframe ----
        session.evaluate('window.__addCaptchaFrame()')
        time.sleep(0.2)
        st = g.battle_state()
        check('抓到 captcha iframe（src 有回報）',
              any('challenges.cloudflare.com' in s for s in (st.get('frames') or [])),
              repr(st.get('frames')))
        raised = False
        try:
            g.check_challenge(st)
        except g.CaptchaDetected as e:
            raised = True
            detail = str(e)
        check('check_challenge() 因 captcha iframe 拋 CaptchaDetected', raised,
              detail if raised else '')

        # ---- 驗證頁偵測：DOM 節點（沒有文字也抓得到）----
        session.evaluate('document.querySelectorAll("iframe")[0].remove()')
        session.evaluate('window.__addCaptchaMark()')
        time.sleep(0.2)
        st = g.battle_state()
        check('抓到 .g-recaptcha 節點', '.g-recaptcha' in (st.get('marks') or []),
              repr(st.get('marks')))
        raised = False
        try:
            g.check_challenge(st)
        except g.CaptchaDetected:
            raised = True
        check('check_challenge() 因 DOM 節點拋 CaptchaDetected', raised)

        # ---- 正常頁不誤報 ----
        session.evaluate('document.querySelector(".g-recaptcha").remove()')
        time.sleep(0.2)
        ok = True
        try:
            g.check_challenge(g.battle_state())
        except g.CaptchaDetected:
            ok = False
        check('乾淨頁面不會誤報驗證頁', ok)

        # ---- CDP 呼叫量：一次 probe 只打一次 evaluate ----
        calls = {'n': 0}
        real_eval = session.evaluate

        def counting_eval(expr, timeout=None):
            calls['n'] += 1
            return real_eval(expr, timeout)

        session.evaluate = counting_eval
        try:
            g.battle_state()
        finally:
            session.evaluate = real_eval
        check('一次 battle_state() 只打 1 次 Runtime.evaluate', calls['n'] == 1,
              '實際 %d 次' % calls['n'])

        # ---- R1：只點「真的點得到」的元素（用真的誘餌驗）----
        session.evaluate('window.__events = []')
        found = g.click_text('抓我')
        time.sleep(0.4)
        events = session.evaluate('window.__events') or []
        downs = [e for e in events if e['type'] == 'mousedown']
        check('click_text 找到「抓我」', found)
        check('點到看得見的那個，不是 opacity:0 的 6x6 誘餌（x≈200, y≈150）',
              bool(downs) and abs(downs[-1]['x'] - 200) <= 8 and abs(downs[-1]['y'] - 150) <= 8,
              str(downs[-1:] if downs else None))

        check('被兄弟節點蓋住的按鈕不會被當成目標', g.click_sel('#covered') is False)
        check('aria-hidden 子樹裡的按鈕不會被當成目標', g.click_sel('#aria-btn') is False)
        check('正常按鈕仍然點得到（沒有誤殺）', g.click_sel('#real-btn') is True)

        cards = g.list_cards()
        check('卡片掃描跳過 opacity:0 的誘餌卡片，只回報正常那張',
              len(cards) == 1 and cards[0].get('count') == 3 and cards[0].get('hp') == 80.0,
              str(cards))
        check('畫面外的卡片仍然掃得到（掃描階段不能做 hit-test）',
              bool(cards) and cards[0].get('top', 0) > 800, str(cards[:1]))

        # ---- 救援設定分頁：狀態辨識 + 實際點擊切換 ----
        one = g.preset_state('.btn-search-switch.slot1')
        two = g.preset_state('.btn-search-switch.slot2')
        check('救援設定 1 的選中狀態讀得到', one.get('active') is True and one.get('supported') is True,
              str(one))
        check('救援設定 2 尚未選中，且分頁狀態可辨識', two.get('active') is False
              and two.get('supported') is True, str(two))
        switched = g.ensure_assist_preset(2)
        check('ensure_assist_preset(2) 會點擊並等到救援設定 2 選中',
              switched == 'switched', str(switched))
        check('救援設定 2 現在是 active', g.preset_state('.btn-search-switch.slot2').get('active') is True)
        check('已在救援設定 2 時不重複點擊', g.ensure_assist_preset(2) == 'active')
        switched4 = g.ensure_assist_preset(4)
        check('ensure_assist_preset(4) 會點擊並等到救援設定 4 選中',
              switched4 == 'switched', str(switched4))
        check('救援設定 4 現在是 active',
              g.preset_state('.btn-search-switch.slot4').get('active') is True)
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
