# -*- coding: utf-8 -*-
"""真實 Chrome 整合測試：單次流程（進場 → FULL AUTO → 撤退）。

用獨立的 headless Chrome + 本地 file:// 假 GBF 頁面，真正透過 CDP 滑鼠事件
點擊サポーター OK、FULL、右上 menu、撤退、撤退確認 OK；不會碰登入資料或真遊戲。

用法：
    python tests/live_one_cycle.py
"""

import os
import shutil
import sys
import tempfile
import time
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cdp          # noqa: E402
import gbf_cdp as g  # noqa: E402
import gbf_runtime   # noqa: E402

PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<title>グランブルー グランブルーファンタジー one-cycle test</title>
<style>
  [hidden] { display: none !important; }
  body { margin: 0; font: 16px sans-serif; }
  button, .btn-auto, .btn-raid-menu, .btn-withdrow {
    display: block; width: 180px; height: 48px; margin: 12px; cursor: pointer;
  }
  .btn-auto { background: #4a7; }
  .btn-raid-menu { background: #48c; }
  .btn-withdrow { background: #c44; }
  .btn-result { display: block; width: 180px; height: 48px; margin: 12px; background: #a63; }
  /* GBF 的覆蓋層可能 pointer-events:none，真正按鈕子元素才 auto */
  .pop-raid-menu, .pop-usual { margin: 12px; padding: 12px; border: 2px solid #333;
                               pointer-events: none; }
  .pop-raid-menu .btn-withdrow, .pop-usual .btn-usual-ok { pointer-events: auto; }
</style></head>
<body>
<div id="top">
  <h1>クエストリスト</h1>
  <p>安全なトップ画面</p>
</div>

<div id="supporter" hidden>
  <h1>サポーター</h1>
  <p>選択したサポーターでクエストに挑戦します。</p>
  <button id="supporter-ok" class="btn-usual-ok"
          data-quest-id="104061" data-type-id="3">OK</button>
</div>

<div id="battle" hidden>
  <div id="js-turn-num-count"><div></div></div>
  <div id="full" class="btn-auto">FULL AUTO</div>
  <div style="position:relative;width:220px;height:140px;">
    <div id="raid-menu-covered" class="btn-raid-menu menu"
         style="position:absolute;left:12px;top:80px;"></div>
    <div id="raid-menu" class="btn-raid-menu menu"
         style="position:absolute;left:24px;top:60px;z-index:2;"></div>
  </div>

  <div id="raid-popup" class="pop-raid-menu" hidden>
    <div class="prt-popup-header">バトルメニュー</div>
    <div class="prt-menu-list menu-command-area">
      <div id="withdraw" class="btn-withdrow btn-red-m"></div>
    </div>
  </div>

  <div id="retreat-confirm" class="pop-usual pop-result-withdraw single" hidden>
    <div class="prt-popup-header">撤退確認</div>
    <div class="prt-lose">
      <div class="txt-lose-notice">撤退した場合、このクエストで獲得したアイテム・経験値・ルピは入手できません</div>
    </div>
    <button id="retreat-ok" class="btn-usual-ok">OK</button>
    <button id="retreat-cancel" class="btn-usual-close">キャンセル</button>
  </div>

  <!-- 實測：確認撤退後 URL 仍可能是 #raid/...，但會切到這個「撤退完成」畫面 -->
  <div id="command-end" class="prt-command-end retire" hidden>
    <div id="result-btn" class="btn-result">RESULT</div>
  </div>
</div>

<div id="decoy-pop" class="pop-usual" hidden>
  <div>これは別の確認です。</div>
  <button id="decoy-ok" class="btn-usual-ok">OK</button>
</div>

<div id="result" hidden>
  <h1>リザルト</h1>
  <p>このバトルで獲得できる報酬はありません。</p>
</div>

<script>
  const $ = (id) => document.getElementById(id);
  let saved = null;
  try { saved = JSON.parse(window.name || 'null'); } catch (e) { saved = null; }
  const st = (saved && typeof saved === 'object') ? saved : {};
  st.events = Array.isArray(st.events) ? st.events : [];
  st.fullAt = st.fullAt || 0;
  st.turn2At = st.turn2At || 0;
  st.withdrawAt = st.withdrawAt || 0;
  st.menuClickCount = st.menuClickCount || 0;
  st.leftBattle = !!st.leftBattle;
  st.reloads = st.reloads || 0;
  st.resultOpens = st.resultOpens || 0;
  st.retireNextCount = st.retireNextCount || 0;

  function sync() {
    window.__events = st.events;
    window.__fullAt = st.fullAt;
    window.__turn2At = st.turn2At;
    window.__withdrawAt = st.withdrawAt;
    window.__menuClickCount = st.menuClickCount;
    window.__leftBattle = st.leftBattle;
    window.__reloadCount = st.reloads;
    window.__resultOpens = st.resultOpens;
    window.__retireNextCount = st.retireNextCount;
    window.name = JSON.stringify(st);
  }
  sync();

  if (location.hash === '#quest/supporter/104061/3') {
    $('top').hidden = true;
    $('supporter').hidden = false;
    $('battle').hidden = true;
  } else if (location.hash.indexOf('#raid/') === 0) {
    // TURN 2 後 reload 會停掉 FULL AUTO，但戰鬥仍停在 TURN 2、可操作。
    $('top').hidden = true;
    $('supporter').hidden = true;
    $('battle').hidden = false;
    document.querySelector('#js-turn-num-count > div').className = 'num-info2';
    st.reloads += 1;
    sync();
  } else if (location.hash.indexOf('#result/empty/') === 0) {
    $('top').hidden = true;
    $('supporter').hidden = true;
    $('battle').hidden = true;
    $('result').hidden = false;
    st.resultOpens += 1;
    sync();
  } else {
    $('top').hidden = false;
    $('supporter').hidden = true;
    $('battle').hidden = true;
  }
  window.__fixtureReady = true;

  window.addEventListener('hashchange', function () {
    if (location.hash.indexOf('#result/empty/') === 0) {
      $('top').hidden = true;
      $('supporter').hidden = true;
      $('battle').hidden = true;
      $('command-end').hidden = true;
      $('result').hidden = false;
      st.resultOpens += 1;
      sync();
    }
  });

  $('supporter-ok').addEventListener('click', function () {
    st.events.push('supporter-ok');
    $('supporter').hidden = true;
    $('battle').hidden = false;
    document.querySelector('#js-turn-num-count > div').className = 'num-info1';
    location.hash = '#raid/999';
    sync();
  });
  $('full').addEventListener('click', function () {
    st.events.push('full');
    st.fullAt = Date.now();
    sync();
    setTimeout(function () {
      document.querySelector('#js-turn-num-count > div').className = 'num-info2';
      st.turn2At = Date.now();
      sync();
    }, 300);
  });
  $('raid-menu').addEventListener('click', function () {
    // 模擬第一次點擊被 full-auto 的動畫遮罩接走：沒有開成選單，需要重試。
    st.menuClickCount += 1;
    if (st.menuClickCount < 2) { sync(); return; }
    st.events.push('menu');
    $('raid-popup').hidden = false;
    sync();
  });
  $('withdraw').addEventListener('click', function () {
    st.events.push('withdraw');
    st.withdrawAt = Date.now();
    $('raid-popup').hidden = true;
    $('retreat-confirm').hidden = false;
    sync();
  });
  $('retreat-ok').addEventListener('click', function () {
    st.events.push('retreat-ok');
    $('retreat-confirm').hidden = true;
    $('full').hidden = true;
    $('command-end').hidden = false;
    st.leftBattle = true;
    sync();
  });
  $('result-btn').addEventListener('click', function () {
    // 實測：撤退完成畫面的「Next ▶」按一次 -> #result/empty/<同一個 raid id>
    st.events.push('retire-next');
    st.retireNextCount += 1;
    sync();
    location.hash = '#result/empty/999';
  });
</script>
</body></html>
"""

CHECKS = []


def check(name, ok, detail=''):
    CHECKS.append(bool(ok))
    print('[%s] %s%s' % ('PASS' if ok else 'FAIL', name,
                         ('  <- %s' % detail) if (detail and not ok) else ''))
    return bool(ok)


def main():
    chrome = cdp.find_chrome()
    if not chrome:
        print('找不到 chrome.exe，跳過（用 --chrome 指定路徑）')
        return 2
    print('chrome:', chrome)

    workdir = tempfile.mkdtemp(prefix='gbf-one-cycle-selftest-')
    page_path = os.path.join(workdir, 'granbluefantasy.html')
    with open(page_path, 'w', encoding='utf-8') as f:
        f.write(PAGE)
    page_url = 'file:///' + page_path.replace('\\', '/')
    target = page_url + '#quest/supporter/104061/3'
    profile = os.path.join(workdir, 'profile')
    port = cdp.free_port()
    session = None
    try:
        gbf_runtime.RT.clear_stop()
        g.CFG['notify_popup'] = False
        proc = cdp.launch_chrome(
            port, profile, url=page_url, chrome=chrome,
            extra=('--headless=new', '--window-size=1000,800', '--disable-gpu'))
        if not check('Chrome 帶 debug port 啟動成功',
                     cdp.wait_debug_port(port, timeout=60), 'port %d' % port):
            return 1
        target_info = cdp.find_gbf_target(port)
        check('/json/list 找到測試分頁', target_info is not None)
        if not target_info:
            return 1
        session = cdp.CDP(target_info['webSocketDebuggerUrl'])
        g.TAB = session
        g.PORT = port
        g.TARGET_ID = target_info.get('id')
        g._VP[0] = None
        for _ in range(100):
            if session.evaluate('window.__fixtureReady === true'):
                break
            time.sleep(0.1)

        check('假頁面初始在安全頁（不是戰鬥 URL）',
              '#raid' not in (g.page_url() or ''), repr(g.page_url()))
        check('沒有選單／撤退確認時不會產生可點座標',
              g.retreat_menu_point() is None and g.retreat_confirm_point() is None)
        session.evaluate('document.getElementById("decoy-pop").hidden = false')
        check('普通彈窗的 OK 不會被當成撤退確認',
              g.retreat_confirm_point() is None)
        session.evaluate('document.getElementById("decoy-pop").hidden = true')

        reason = g.run_one_cycle(url=target)
        events = session.evaluate('window.__events') or []
        check('單次流程回報完成（含 Next）',
              reason == '單次流程完成：進場 → FULL AUTO → TURN 2 → 撤退 → Next',
              repr(reason))
        check('依序點了：サポーター OK → FULL → menu → 撤退 → 確認 OK → Next',
              events == ['supporter-ok', 'full', 'menu', 'withdraw', 'retreat-ok',
                         'retire-next'],
              repr(events))
        check('按一次撤退完成畫面的 Next（.prt-command-end.retire .btn-result）後到結果畫面',
              session.evaluate('location.hash') == '#result/empty/999' and
              session.evaluate('window.__retireNextCount === 1'),
              repr(session.evaluate('location.hash')))
        check('完成後停在結果畫面（已離開撤退畫面，不再開舊的結果連結）',
              session.evaluate('window.__leftBattle === true && '
                               'document.getElementById("battle").hidden === true && '
                               'document.getElementById("retreat-confirm").hidden === true && '
                               'document.getElementById("command-end").hidden === true && '
                               'document.getElementById("result").hidden === false'))
        check('有等到 TURN 2 後才開 menu 撤退',
              bool(session.evaluate('window.__turn2At >= window.__fullAt && '
                                    'window.__withdrawAt >= window.__turn2At')))
        check('TURN 2 後有 reload 停掉 FULL AUTO', bool(session.evaluate(
            'window.__reloadCount >= 1')))
        check('第一次 menu 點擊被動畫遮罩接走後會重試並成功',
              bool(session.evaluate('window.__menuClickCount >= 2 && '
                                    'window.__events.indexOf("menu") >= 0')))

        # ---- 循環：Next 到結果畫面後，直接回 supporter 網址繼續下一輪 ----
        session.evaluate('window.name = ""')
        session.send('Page.navigate', {'url': page_url}, timeout=30)
        for _ in range(100):
            try:
                if session.evaluate('window.__fixtureReady === true'):
                    break
            except Exception:
                pass
            time.sleep(0.1)
        with mock.patch.object(
                g, 'stop_requested',
                side_effect=lambda: (session.evaluate('window.__events') or [])
                .count('retire-next') >= 2):
            reason_loop = g.run_one_cycle(url=target, loop=True)
        events_loop = session.evaluate('window.__events') or []
        expected_loop = ['supporter-ok', 'full', 'menu', 'withdraw', 'retreat-ok',
                         'retire-next'] * 2
        check('循環：每輪 Next 後都回到 supporter 網址再進下一輪（共兩輪）',
              events_loop == expected_loop, repr(events_loop))
        check('循環：兩輪各只按一次 Next，最後停在結果畫面',
              bool(session.evaluate(
                  'window.__retireNextCount === 2 && '
                  'location.hash === "#result/empty/999" && '
                  'document.getElementById("result").hidden === false')),
              repr(session.evaluate('location.hash')))
        check('循環：安全停止在第二輪完成後生效',
              reason_loop == '單次流程完成：進場 → FULL AUTO → TURN 2 → 撤退 → Next',
              repr(reason_loop))
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        try:
            cdp.kill_launched_chrome()
        except Exception:
            pass
        shutil.rmtree(workdir, ignore_errors=True)

    failed = [c for c in CHECKS if not c]
    print('\n%d/%d 項通過' % (len(CHECKS) - len(failed), len(CHECKS)))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
