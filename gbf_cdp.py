# -*- coding: utf-8 -*-
"""GBF 自動刷本 —— CDP 版（不搶滑鼠、不搶 foreground）。

與 gbf-auto 完全獨立的另一份實作，兩邊可以分開執行（但不要同時開啟，會互相衝突）。

做法：
- 輸入：CDP `Input.dispatchMouseEvent`（頁面收到的是 isTrusted 真事件，
  但**不會移動你機器的實體游標**、不需要前景視窗）
- 讀遊戲狀態：`Runtime.evaluate` 直接讀 DOM
  （救援一覧每張卡的 HP%、人數、倒數、位置全部是 DOM 元素，不用靠看圖估計）
- 看戰鬥畫面：`Page.captureScreenshot`（TURN 模板比對用）
- 更新頁面：`Page.reload`；返回列表：`Page.navigate`

座標系：**viewport CSS px**（與 `Input.dispatchMouseEvent` 一致）。
列表頁所有按鈕都用 DOM selector／文字定位，不靠座標；
戰鬥畫面是 canvas，只有少數座標常數要校準（`CFG` 有註明）。

停止：console Ctrl+C。
"""

import argparse
import base64
import io
import json
import math
import os
import random
import re
import signal
import sys
import threading
import time
from collections import deque

import numpy as np
from PIL import Image

import cdp
import gbf_config
import gbf_runtime
from gbf_runtime import (RT, StopRequested, check_stop, set_phase, sleep_i,
                         stop_requested)

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(HERE, 'gbf_cdp.log')
PORT_FILE = os.path.join(HERE, '.debug_port')
_REF_IMG = Image.open(os.path.join(HERE, 'ref_turn1.png')).convert('L')
REF = np.asarray(_REF_IMG, dtype=float).ravel()
REF_NORM = (REF - REF.mean()) / (REF.std() + 1e-6)
REF_SHAPE = _REF_IMG.size      # ref_turn1.png 的 (w, h)

# ===================== 可調設定 =====================
# 預設值與「設定頁要顯示什麼」都住在 gbf_config.py —— 那是設定的唯一真相來源。
# 啟動時會讀 config.json 覆蓋這裡（見 load_config()／apply_config()），
# 所以命令列版與 UI 版看到的一定是同一組預設值。
CFG = gbf_config.defaults()
# 設定的版本號只有一個來源：`RT.config_rev`（每次 apply_config() +1）。
# 刻意不再另外維護一個模組層的計數器 —— 兩個版本號一定會有人忘記同步。
_PROBE_CACHE = {}      # (RT.config_rev, skip_cutin) -> 已經編好的 PROBE_JS

# 掛上日誌檔：保持單一句柄、超過 5 MB 就輪替（舊版每寫一行都 open/close 一次，
# 而且檔案會無限長大）。
try:
    RT.attach_log_file(LOG_FILE)
except Exception:
    pass

# 驗證／反機器人頁面的網址特徵：URL 與 iframe src 都套這個。
# 只看 innerText 會漏掉「驗證框在 iframe 裡」或字體替換／語系切換的情況。
CHALLENGE_URL_RE = re.compile(
    r'challenges\.cloudflare\.com'
    r'|/cdn-cgi/(?:challenge-platform|l/chk_)'
    r'|recaptcha|hcaptcha|captcha'
    r'|geo\.captcha-delivery\.com'
    r'|/_sec/cp_challenge/'
    r'|perimeterx|datadome'
    r'|access[-_/]?verification',
    re.I)

# 驗證元件的 DOM 特徵（純文字比對被繞過時還有這一層）
CHALLENGE_MARK_SELS = (
    '[class*=captcha]', '[id*=captcha]', '[data-sitekey]',
    '.g-recaptcha', '#cf-wrapper', '#challenge-form', '[id*=challenge-form]',
)

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


class CaptchaDetected(Exception):
    """Access Verification 出現：一定要立即停止 input，交回人手。"""


class TabLost(Exception):
    """GBF 分頁／CDP 連線不見了。"""


class NeedsLogin(Exception):
    """停在登入／帳號選擇／遊戲初始設定畫面：要人手介入，不是程式壞了。

    刻意做成例外而不是 `return`：這樣 `run_session()` 才能把「結束原因」
    講清楚（UI 顯示的是結束原因，不是 console 訊息）。
    """


TAB = None          # cdp.CDP 連線
TARGET_ID = None    # 目前連線的 target id
LIST_URL = None     # 返回列表要 navigate 到哪裡
PORT = None
STOPPED = False     # 已經進入安全停止（案發現場都留好了）—— 不再送出任何輸入
BATTLES_DONE = 0
MAX_BATTLES = 0     # >0 時打到這麼多場就正常結束（方便做有界的測試）
KEEP_CHROME = False
SKIP_CUTIN = True   # 偵測到長動畫（cut-in）就 reload 跳過；--no-skip-cutin 可關
_MOUSE = [300, 300]   # 上次送出到頁面的 hover 位置（CDP 讀不到真實 hover，所以自己記錄）
_VP = [None]

# 最近做過什麼：停止時一起寫進 JSON，方便回放排查
TRAIL = deque(maxlen=40)


def log(*a):
    """印到 console，同時寫進日誌檔（由 RT 負責）並推給 Web UI。"""
    text = ' '.join(str(x) for x in a)
    line = time.strftime('%H:%M:%S') + ' ' + text
    print(line, flush=True)
    try:
        RT.emit(text, ts=line[:8])
    except Exception:
        pass


def note(action, **extra):
    """記錄一個動作到 TRAIL（不印 log，避免洗畫面）。"""
    item = {'t': time.strftime('%H:%M:%S'), 'a': action}
    for key, value in extra.items():
        item[key] = value
    TRAIL.append(item)
    try:
        RT.note_action(item)
    except Exception:
        pass
    return item


def trail_snapshot(n=20):
    return list(TRAIL)[-n:]


# ===================== 模擬真人隨機性 =====================
def rnd(a, b):
    return random.uniform(a, b)


# ===================== 連線管理 =====================
def connect(port, prefer_id=None):
    """連線到 GBF 分頁；回傳 (CDP, target_id)。"""
    target = None
    if prefer_id:
        for t in cdp.list_targets(port):
            if t.get('id') == prefer_id:
                target = t
                break
    if target is None or target.get('type') != 'page':
        target = cdp.find_gbf_target(port, CFG['url_marker'], CFG['title_markers'])
    if not target:
        raise TabLost('找不到 GBF 分頁（請確認 Chrome 開著 game.granbluefantasy.jp）')
    ws_url = target.get('webSocketDebuggerUrl')
    if not ws_url:
        raise TabLost('target 沒有 webSocketDebuggerUrl')
    return cdp.CDP(ws_url), target.get('id')


def bind(port, prefer_id=None):
    global TAB, TARGET_ID
    if TAB is not None:
        try:
            TAB.close()
        except Exception:
            pass
    TAB, TARGET_ID = connect(port, prefer_id)
    _VP[0] = None
    _MOUSE[:] = [300, 300]        # 新 document：hover 位置要重新累積
    try:
        RT.set_chrome(port=port, connected=True)
    except Exception:
        pass
    return TAB


def cdp_call(method, params=None, timeout=None):
    """只用於安全的讀取／導航 command（這類 command 才可以在斷線重連後重試）。"""
    global TAB
    try:
        return TAB.send(method, params, timeout)
    except (ConnectionError, TimeoutError, OSError):
        log('！CDP 連線斷了 -> 重新連線')
        bind(PORT, TARGET_ID)
        return TAB.send(method, params, timeout)


def evaluate(expression, timeout=None):
    try:
        return TAB.evaluate(expression, timeout)
    except (ConnectionError, TimeoutError, OSError):
        log('！CDP 連線斷了 -> 重新連線')
        bind(PORT, TARGET_ID)
        return TAB.evaluate(expression, timeout)


def page_url():
    return page_info()[0]


def page_title():
    return page_info()[1]


GFB_INFO_JS = "({url: String(location.href), title: String(document.title)})"


def page_info():
    """一次 CDP 呼叫同時拿到網址與標題。

    舊版 `is_gbf_page()` 要打兩次 `Runtime.evaluate`（先讀 location.href，
    再讀 document.title），而它是最常被呼叫的函式 —— 每次點擊前後各一次。
    合併之後等於把最熱的路徑砍掉一半。
    """
    try:
        info = evaluate(GFB_INFO_JS)
    except Exception as e:
        raise TabLost('讀網址／標題失敗：%r' % (e,))
    if not isinstance(info, dict):
        # 正常瀏覽器一定回物件；回別的東西（極端情況／假 TAB）就當作讀不到，
        # 讓上層走「不是 GBF 分頁」的安全路徑，而不是在這裡爆掉。
        return '', ''
    return info.get('url') or '', info.get('title') or ''


def is_gbf_page():
    """GBF 分頁還在嗎？標題／URL 對不上就當作不是（例如 CAPTCHA 頁會變成英文標題）。"""
    try:
        url, title = page_info()
    except TabLost:
        return False
    try:
        RT.set_chrome(connected=True, url=url, title=title)
    except Exception:
        pass
    if CFG['url_marker'] and CFG['url_marker'] not in url:
        return False
    return any(m in title for m in CFG['title_markers'])


# ===================== 畫面：文字／截圖 =====================
def captcha_present(txt):
    t = (txt or '').lower()
    return any(m in t for m in CFG['captcha_markers'])


def challenge_signals(state):
    """從 probe 回傳值找出所有「這是驗證／反機器人頁面」的跡象。

    只比對 innerText 會漏掉兩種情況：驗證框其實在 iframe 裡，或是靠字體替換／
    語系切換讓文字對不上。所以另外看 URL、iframe src 與 DOM 節點特徵。
    """
    state = state or {}
    out = []
    url = state.get('url') or ''
    if CHALLENGE_URL_RE.search(url):
        out.append('url=%s' % url[:120])
    for src in (state.get('frames') or []):
        if CHALLENGE_URL_RE.search(src or ''):
            out.append('iframe=%s' % (src or '')[:120])
    for mark in (state.get('marks') or []):
        out.append('dom=%s' % mark)
    return out


def check_challenge(state):
    """probe 結果有驗證跡象就立刻拋 CaptchaDetected（由呼叫端負責停機）。"""
    signals = challenge_signals(state)
    if signals:
        raise CaptchaDetected('；'.join(signals[:4]))
    return signals


# ===================== 安全停止：留下完整案發現場 =====================
def _notify(message, title='GBF CDP 已停止'):
    """本機通知：console bell + Windows 系統嗶聲（不阻塞、不搶焦點）。

    CFG['notify_popup'] 打開才會額外跳一個 MessageBox。
    """
    try:
        sys.stdout.write('\a')
        sys.stdout.flush()
    except Exception:
        pass

    def _beep():
        try:
            import winsound
            for freq in (880, 660, 880):
                winsound.Beep(freq, 180)
        except Exception:
            pass

    try:
        threading.Thread(target=_beep, daemon=True).start()
    except Exception:
        pass

    if not CFG['notify_popup']:
        return

    def _popup():
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, '%s\n\n%s' % (message, title), title,
                0x00000030 | 0x00040000)          # MB_ICONWARNING | MB_TOPMOST
        except Exception:
            pass

    try:
        threading.Thread(target=_popup, daemon=True).start()
    except Exception:
        pass


def stop_and_capture(reason, kind='stop', extra=None, capture=True):
    """安全停止：留下截圖 + JSON 案發現場，之後不再送出任何輸入。

    capture=False 用在「使用者自己按停止」的情況：那種情況沒有必要留截圖
    （也少一次 CDP 呼叫），但仍然要寫下原因，方便日後回看。
    """
    global STOPPED
    STOPPED = True
    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    url = title = ''
    try:
        url = page_url() or ''
    except Exception:
        pass
    try:
        title = page_title() or ''
    except Exception:
        pass
    try:
        vp = list(viewport())
    except Exception:
        vp = []
    shot_name = 'captcha_stop.png' if kind == 'captcha' else 'stop_%s.png' % kind
    if capture:
        try:
            screenshot().save(os.path.join(HERE, shot_name))
        except Exception as e:
            log('停止截圖失敗', repr(e))
            shot_name = None
    else:
        shot_name = None
    record = {
        'time': stamp,
        'kind': kind,
        'reason': reason,
        'url': url,
        'title': title,
        'viewport': vp,
        'battles_done': BATTLES_DONE,
        'cooldown': {k: CFG[k] for k in ('max3_rest', 'list_wait', 'battle_turn_wait')},
        'screenshot': shot_name,
        'json': None,                 # 下面寫檔成功後補上檔名（控制台要顯示）
        'recent_actions': trail_snapshot(20),
    }
    if extra:
        record.update(extra)
    json_name = 'captcha_stop.json' if kind == 'captcha' else 'stop_%s.json' % kind
    try:
        with open(os.path.join(HERE, json_name), 'w', encoding='utf-8') as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log('寫入停止記錄失敗', repr(e))
        json_name = None
    record['json'] = json_name
    log('！' * 24)
    log('！！ 安全停止（%s）：%s' % (kind, reason))
    log('！！ 時間 %s' % stamp)
    log('！！ 網址 %s' % (url or '?'))
    log('！！ 現場 %s / %s' % (shot_name or '(截圖失敗)', json_name or '(記錄失敗)'))
    log('！' * 24)
    try:
        RT.set_stop_record(record)
        RT.set_phase('error' if kind in ('captcha', 'error', 'offpage', 'disconnect')
                     else 'stopping')
    except Exception:
        pass
    _notify('%s\n%s' % (reason, url or ''))
    return record


def handle_captcha_stop(reason='Access Verification 出現'):
    """向後相容的入口；實際工作交給 stop_and_capture。"""
    return stop_and_capture(reason, kind='captcha')


def read_text():
    txt = evaluate('document.body ? document.body.innerText : ""') or ''
    if captcha_present(txt):
        raise CaptchaDetected('Access Verification：%r' % txt[:80])
    return txt


VIEWPORT_JS = "({x: window.scrollX, y: window.scrollY, w: window.innerWidth, h: window.innerHeight})"


def viewport():
    if _VP[0] is None:
        metrics = cdp_call('Page.getLayoutMetrics')
        vp = metrics.get('cssLayoutViewport') or metrics.get('layoutViewport') or {}
        width = int(vp.get('clientWidth') or 0)
        height = int(vp.get('clientHeight') or 0)
        if not width or not height:
            info = evaluate(VIEWPORT_JS) or {}
            width, height = int(info.get('w') or 0), int(info.get('h') or 0)
        _VP[0] = (width, height)
    return _VP[0]


def refresh_viewport(width, height):
    """用 probe 順便回報的視窗尺寸更新快取。

    舊版快取只在 bind() 時清掉，所以**執行中把 Chrome 視窗拉大或縮小**之後，
    點擊座標會一直被夾在舊的 width/height 裡 —— 這是實測使用者會遇到的情況。
    這裡只在差距夠大（>16px，一定是真的被調整大小）才更新，避免白做工。
    """
    if not width or not height:
        return
    try:
        width, height = int(width), int(height)
    except (TypeError, ValueError):
        return
    cur = _VP[0]
    if cur is None:
        _VP[0] = (width, height)
    elif abs(cur[0] - width) > 16 or abs(cur[1] - height) > 16:
        log('視窗尺寸改變 %sx%s -> %sx%s' % (cur[0], cur[1], width, height))
        _VP[0] = (width, height)


def screenshot():
    """viewport 截圖，scale=1，所以圖上 pixel == viewport CSS px == click 座標。"""
    info = evaluate(VIEWPORT_JS) or {}
    width, height = viewport()          # clientWidth/Height：不包含 scrollbar
    result = cdp_call('Page.captureScreenshot', {
        'format': 'png',
        'fromSurface': True,
        'captureBeyondViewport': False,
        'clip': {'x': int(info.get('x') or 0), 'y': int(info.get('y') or 0),
                 'width': width, 'height': height, 'scale': 1},
    }, timeout=20)
    data = result.get('data')
    if not data:
        raise TabLost('Page.captureScreenshot 沒有回傳圖片')
    return Image.open(io.BytesIO(base64.b64decode(data))).convert('RGB')


def turn_sim(img):
    """TURN1 模板比對；crop 用 viewport CSS 座標（會 resize 到模板大小）。"""
    crop = img.crop(CFG['turn_crop']).convert('L')
    if crop.size != REF_SHAPE:
        crop = crop.resize(REF_SHAPE)
    c = np.asarray(crop, dtype=float).ravel()
    a = (c - c.mean()) / (c.std() + 1e-6)
    return float((a * REF_NORM).mean())


# 畫面狀態：一次 probe 就把「回合、FULL 是否出現、有沒有彈窗、是不是結算頁、
# 有沒有驗證跡象」全部拿回來（小 payload）。
#
# 為什麼要合併：舊版這一圈每輪打兩次 Runtime.evaluate（一次整頁 innerText、
# 一次讀回合），每輪間隔 0.4~0.7 秒、最多跑 90 秒 —— 單場戰鬥約 600 次
# round-trip，而且一半是把整頁 innerText 序列化過 WebSocket。現在一輪只打一次。
#
# - #js-turn-num-count 裡的 num-infoN = 現在第幾回合（TURN1 -> num-info1）
# - .btn-auto 可見 = 戰鬥畫面已經可以出招
# - .btn-usual-ok 可見 = 有彈窗，這時候才值得去做昂貴的 innerText 讀取
PROBE_JS = """
(() => {
  const vis = function (el) {
    if (!el) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };
  const digits = Array.prototype.map.call(
      document.querySelectorAll('#js-turn-num-count > div'), function (e) {
        const m = /num-info(\\d)/.exec(e.className || '');
        return m ? m[1] : '';
      }).join('');
  const frames = [];
  try {
    Array.prototype.forEach.call(document.querySelectorAll('iframe'), function (f) {
      try { frames.push(String(f.src || '')); } catch (e) { frames.push(''); }
    });
  } catch (e) {}
  const marks = [];
  try {
    __MARK_SELS__.forEach(function (s) {
      try { if (document.querySelector(s)) marks.push(s); } catch (e) {}
    });
  } catch (e) {}
  const cutin = [];
  try {
    __CUTIN_SELS__.forEach(function (s) {
      try {
        const el = document.querySelector(s);
        if (el) cutin.push(String(el.textContent || '').trim());
      } catch (e) {}
    });
  } catch (e) {}
  return {
    turn: digits || null,
    ready: vis(document.querySelector(__AUTO_SEL__)),
    dialog: vis(document.querySelector(__OK_SEL__)),
    result: String(document.URL).indexOf('result_multi') >= 0,
    url: String(document.URL),
    // 與 Page.getLayoutMetrics 的 cssLayoutViewport 同義（不含 scrollbar），
    // 用來偵測「執行中 Chrome 視窗被調整大小」，讓 viewport 快取不會過期。
    w: document.documentElement ? document.documentElement.clientWidth : 0,
    h: document.documentElement ? document.documentElement.clientHeight : 0,
    frames: frames,
    marks: marks,
    cutin: cutin.join(' ').slice(0, 300)
  };
})()
""".strip()


def _probe_js():
    """已經把 selector 填好的 PROBE_JS，依「設定版本 + 跳動畫開關」快取。

    舊版每一次 `battle_state()` 都對同一段 50 行字串做 4 次 `.replace()`；
    一場戰鬥大約 50 輪，等於每場白做 200 次字串掃描。
    """
    key = (RT.config_rev, bool(SKIP_CUTIN))
    js = _PROBE_CACHE.get(key)
    if js is None:
        # cut-in 的 selector 只在真的要跳過動畫時才編進 probe，不然每輪白做一次查詢
        cutin_sels = list(CFG['cutin_sels']) if SKIP_CUTIN else []
        js = (PROBE_JS
              .replace('__MARK_SELS__', _jstr(list(CHALLENGE_MARK_SELS)))
              .replace('__CUTIN_SELS__', _jstr(cutin_sels))
              .replace('__AUTO_SEL__', _jstr(CFG['full_attack_sel']))
              .replace('__OK_SEL__', _jstr(CFG['ok_sel'])))
        _PROBE_CACHE.clear()          # 只留最新的那一份
        _PROBE_CACHE[key] = js
    return js


def battle_state():
    """一次 CDP 呼叫拿到所有畫面狀態；讀不到回傳 {}。"""
    try:
        st = evaluate(_probe_js()) or {}
    except Exception as e:
        log('讀畫面狀態失敗', repr(e))
        return {}
    refresh_viewport(st.get('w'), st.get('h'))
    return st


def turn_number(state=None):
    """現在第幾回合（讀 DOM）；讀不到回傳 None。"""
    st = state if state is not None else battle_state()
    try:
        return int(st.get('turn'))
    except (TypeError, ValueError, AttributeError):
        return None


def wait_battle_ready(timeout=45.0):
    """等戰鬥畫面出現 FULL 按鈕（＝可以輸入指令），順便取得回合數。

    一次 probe 就同時拿到回合／ready／驗證跡象，不再每輪多打一次 innerText。
    間隔從 poll_min 開始退避到 poll_max。
    """
    deadline = time.time() + timeout
    interval = CFG['poll_min']
    set_phase('wait_ready')
    while True:
        check_stop()                     # 被要求立即停止就不要再等了
        if stop_requested():             # 安全停止：不要在這個時候才進新的一場
            log('收到停止要求 -> 不再等戰鬥畫面')
            return None
        st = battle_state()
        check_challenge(st)              # 驗證頁要立刻停，不能當成「還沒 ready」空轉
        if st.get('ready') and turn_number(st) is not None:
            return st
        now = time.time()
        if now >= deadline:
            return None
        sleep_i(min(interval, max(0.05, deadline - now)))
        interval = min(interval * CFG['poll_growth'], CFG['poll_max'])


def document_token():
    """這個 document 的身分；換頁／reload 之後一定會變。讀不到就回傳 None。

    用 `performance.timeOrigin`（這個 document 開始導覽的時間戳）。它是唯讀的，
    所以不需要往頁面寫任何東西 —— 不必像以前那樣在 window 上掛一個
    `__gbfReloadMark`，也就不會污染遊戲自己的全域命名空間、或跟它撞名。
    """
    try:
        return evaluate('performance.timeOrigin')
    except Exception:
        return None


def reload_and_wait_battle(timeout=45.0):
    """reload 之後要等**新 document** 真的載入了，否則會點擊到舊 DOM（點不到 FULL）。

    做法：reload 前記下 `performance.timeOrigin`，reload 後見到它變了就是新 document。
    """
    before = document_token()
    reload('battle reset')
    if before is not None:
        wait_new_document(before, timeout)
    return wait_battle_ready(timeout)


def wait_new_document(before, timeout):
    """等 reload 之後的新 document 真的到達（這期間不要碰 DOM）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        check_stop()
        sleep_i(0.4)
        now = document_token()
        if now is not None and now != before:
            return True
    return False


def find_anim_marker(txt):
    """畫面上有沒有「動畫很長」的招名／召喚名。回傳命中的那個字串。"""
    t = (txt or '').casefold()
    for marker in CFG['anim_skip_markers']:
        if marker and marker.casefold() in t:
            return marker
    return None


def anim_skip_reason(txt, skips_done, waited, force_due):
    """該不該為了跳過長動畫而 reload？回傳理由字串，或 None。

    刻意寫成純函式：這裡是整段邏輯最容易寫錯的地方（例如備援計時器忘了重新
    上發條，就會在同一輪連續 reload 好幾次）。
    """
    if skips_done >= CFG['anim_skip_max']:
        return None
    marker = find_anim_marker(txt)
    if marker:
        return '畫面出現「%s」' % marker
    if force_due:
        return '等 %.0fs 還沒轉回合' % waited
    return None


# ===================== 輸入（CDP，不移動實體游標） =====================
def _dispatch(mouse_type, x, y, buttons, button='none', click_count=0):
    TAB.send('Input.dispatchMouseEvent', {
        'type': mouse_type,
        'x': float(x),
        'y': float(y),
        'button': button,
        'buttons': buttons,
        'clickCount': click_count,
        'pointerType': 'mouse',
    })


def mouse_move(tx, ty):
    """分幾步 hover 過去（不會移動你機器的游標）。"""
    sx, sy = _MOUSE
    dx, dy = tx - sx, ty - sy
    dist = (dx * dx + dy * dy) ** 0.5
    if dist < 4:
        _dispatch('mouseMoved', tx, ty, 0)
        _MOUSE[0], _MOUSE[1] = tx, ty
        return
    off = rnd(-0.10, 0.10) * dist
    cx = sx + dx * rnd(0.35, 0.65) - dy / dist * off
    cy = sy + dy * rnd(0.35, 0.65) + dx / dist * off
    steps = max(3, min(10, int(dist / 70) + random.randint(1, 3)))
    for i in range(1, steps + 1):
        t = i / steps
        x = int(round((1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t * t * tx))
        y = int(round((1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t * t * ty))
        _dispatch('mouseMoved', x, y, 0)
        sleep_i(rnd(0.004, 0.012))
    _dispatch('mouseMoved', tx, ty, 0)
    _MOUSE[0], _MOUSE[1] = tx, ty


def click_viewport(tx, ty, jit=4, label=None):
    """viewport CSS 座標 click 一下。不需要 foreground，不會搶你的游標。"""
    check_stop()          # 已經被要求立即停止 -> 不要再送出任何輸入
    if not is_gbf_page():
        log('！現在不是 GBF 分頁 -> 不點擊')
        return False
    width, height = viewport()
    tx += random.randint(-jit, jit)
    ty += random.randint(-jit, jit)
    tx = min(max(tx, 2), max(2, width - 3))
    ty = min(max(ty, 2), max(2, height - 3))
    mouse_move(tx, ty)
    sleep_i(rnd(0.05, 0.20))
    if not is_gbf_page():
        log('！點擊前分頁已經不是 GBF -> 不點擊')
        return False
    check_stop()
    _dispatch('mousePressed', tx, ty, 1, 'left', 1)
    sleep_i(rnd(0.03, 0.08))
    _dispatch('mouseReleased', tx, ty, 0, 'left', 1)
    sleep_i(rnd(0.02, 0.06))
    note('click', what=label or 'xy', x=tx, y=ty)
    return True


# 共用：「這個元素真的看得到／點得到嗎？」
#
# 只看 getBoundingClientRect() 的尺寸是不夠的 —— 被遮罩蓋住、opacity:0、
# pointer-events:none、或躲在 aria-hidden / inert 子樹裡的元素一樣有尺寸，
# 但點下去會落到別的元素上（或什麼都點不到）。那會讓腳本卡在重試迴圈，
# 或是點到不該點的東西。
#
# __visible   ：只做樣式／語意檢查，不需要在視窗內 —— 列表掃描用這個，
#               因為候選卡片本來就可能還在畫面外（要靠捲動才進得來）。
# __interactable：__visible 再加上 hit-test，確認中心點真的會打到它。
#               只用於「馬上要按下去」的目標。
#
# ⚠️ hit-test 不能只比對「目標自己」。
# 實測 GBF 的救援卡片是：
#     div.btn-multi-raid                    ← 卡片本體
#       ├─ div.prt-raid-gauge               ← 我們瞄準的 HP 條
#       └─ div.prt-button-cover             ← 真正接收點擊的圖層（兄弟節點！）
# 所以 elementFromPoint() 在 HP 條中心拿到的會是 .prt-button-cover，
# `hit === el || el.contains(hit)` 永遠不成立，變成整張卡片都點不到。
# 正確做法是先往上找出這個元素所屬的「可點擊單位」（__owner），再判斷 hit 是否
# 落在那個單位裡面 —— 這樣既容得下 GBF 的覆蓋層，又仍然擋得住「被別的兄弟節點
# 完全蓋住」的按鈕。
INTERACTABLE_JS = """
const __visible = function (el) {
  if (!el || el.nodeType !== 1) return false;
  const r = el.getBoundingClientRect();
  if (r.width < 2 || r.height < 2) return false;
  const st = getComputedStyle(el);
  if (st.display === 'none' || st.visibility === 'hidden') return false;
  if (st.pointerEvents === 'none') return false;
  if (parseFloat(st.opacity === '' ? '1' : st.opacity) <= 0.1) return false;
  for (let p = el; p && p.nodeType === 1; p = p.parentElement) {
    if (p.getAttribute('aria-hidden') === 'true') return false;
    if (p.hasAttribute('inert')) return false;
  }
  return true;
};
// 這個元素所屬的「可點擊單位」：往上找最近的 <a>/<button>/<input>/<label>，
// 或是 class 以 btn 開頭的容器。找不到就回傳自己。
const __owner = function (el) {
  for (let p = el; p && p.nodeType === 1; p = p.parentElement) {
    const tag = p.tagName;
    if (tag === 'A' || tag === 'BUTTON' || tag === 'INPUT' || tag === 'LABEL') return p;
    const cls = typeof p.className === 'string' ? p.className : '';
    if (cls.split(' ').some(function (c) { return c.indexOf('btn') === 0; })) return p;
    if (p === document.body || p === document.documentElement) break;
  }
  return el;
};
const __interactable = function (el) {
  if (!__visible(el)) return false;
  const r = el.getBoundingClientRect();
  const cx = Math.round(r.left + r.width / 2);
  const cy = Math.round(r.top + r.height / 2);
  if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight) return false;
  let hit = null;
  try { hit = document.elementFromPoint(cx, cy); } catch (e) { return true; }
  if (!hit) return true;          // 問不到就別擋，寧可放行也不要誤殺
  // 中心點最上層必須落在同一個可點擊單位裡（自己、自己的子孫、或所屬容器的子孫）
  if (hit === el || el.contains(hit)) return true;
  const owner = __owner(el);
  return hit === owner || owner.contains(hit);
};
""".strip()

FIND_JS = """
(() => {
  __HELPERS__
  const want = __WANT__;
  const nodes = document.querySelectorAll('a,button,input,div,span,li,p,label');
  let best = null, bestArea = Infinity;
  for (const el of nodes) {
    if ((el.textContent || '').trim() !== want) continue;
    const r = el.getBoundingClientRect();
    if (r.bottom < 0 || r.top > window.innerHeight) continue;
    if (!__interactable(el)) continue;
    const area = r.width * r.height;
    if (area < bestArea) {
      bestArea = area;
      best = {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
    }
  }
  return best;
})()
""".strip()

POINT_JS = """
(() => {
  __HELPERS__
  const el = document.querySelector(__SEL__);
  if (!el) return null;
  if (el.getBoundingClientRect().bottom < 0) return null;
  if (el.getBoundingClientRect().top > window.innerHeight) return null;
  if (!__interactable(el)) return null;
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
})()
""".strip()


def click_text(name, jit=2):
    """用文字找按鈕，再用真 CDP click 點擊（不使用 element.click()，避免 isTrusted=false）。"""
    try:
        point = evaluate(_js(FIND_JS, want=name))
    except Exception as e:
        log('click_text 找不到', name, repr(e))
        return False
    if not point:
        log('click_text：畫面沒有「%s」' % name)
        return False
    return click_viewport(int(point['x']), int(point['y']), jit, label='text:%s' % name)


def click_sel(selector, jit=3):
    """用 CSS selector 找按鈕再點擊（不靠座標）。"""
    point = evaluate(_js(POINT_JS, sel=selector))
    if not point:
        log('click_sel：找不到 %s' % selector)
        return False
    return click_viewport(int(point['x']), int(point['y']), jit, label='sel:%s' % selector)


def click_data_name(name, jit=3):
    """GBF 的圖像按鈕沒有文字，但有 `data-buton-name`（遊戲自己的拼法）屬性 —— 最可靠。"""
    return click_sel('[data-buton-name="%s"]' % name, jit)


def click_ok(fallback=None):
    """彈窗 OK：GBF 標準 .btn-usual-ok -> 文字『OK』-> 座標。

    （順序對調：`.btn-usual-ok` 幾乎一定存在，可以少一次 JS 查詢和少一行 log 噪音。）
    """
    if click_sel(CFG['ok_sel'], jit=2):
        return True
    if click_text('OK'):
        return True
    if fallback:
        log('沒有 OK 元素 -> 用座標', fallback)
        return click_viewport(*fallback)
    return False


def click_close(fallback=None):
    """彈窗「閉じる」：文字 -> 標準 class -> 座標。"""
    if click_text('閉じる'):
        return True
    if click_sel(CFG['close_sel'], jit=2):
        return True
    if fallback:
        log('沒有 閉じる 元素 -> 用座標', fallback)
        return click_viewport(*fallback)
    return False


def click_full():
    """戰鬥畫面的 FULL（自動攻擊）：有 DOM 按鈕就用，沒有才用座標。"""
    if click_sel(CFG['full_attack_sel'], jit=3):
        return True
    return click_viewport(*CFG['full_attack'])


def reload(tag='reload'):
    """等同 F5（用 CDP，不需要前景視窗）。"""
    cdp_call('Page.reload', {'ignoreCache': False}, timeout=25)
    note('reload', tag=tag)
    log(tag, '-> Page.reload')
    return True


# ===================== 救援一覧：DOM 讀取／捲動 =====================
CARDS_JS = """
(() => {
  __HELPERS__
  const RAID = __RAID__;
  const out = [];
  const cards = document.querySelectorAll(__CARD_SEL__);
  for (let i = 0; i < cards.length; i++) {
    const c = cards[i], r = c.getBoundingClientRect();
    if (r.width < 40 || r.height < 30) continue;
    // 看不到的卡片不要當成候選：選中了卻點不到，會讓主迴圈一直重選同一張。
    // （這裡只用 __visible，因為候選本來就可能還在畫面外，要靠捲動才進得來。）
    if (!__visible(c)) continue;
    const q = (s) => { const e = c.querySelector(s); return e ? (e.textContent || '').trim() : ''; };
    const name = q('.txt-raid-name');
    if (RAID && name.indexOf(RAID) < 0) continue;
    let hp = null;
    const g = c.querySelector('.prt-raid-gauge-inner');
    if (g) { const m = /([0-9.]+)%/.exec(g.style.width || ''); if (m) hp = parseFloat(m[1]); }
    let count = null;
    const m2 = /([1-9])\\/6/.exec(q('.prt-flees-in'));
    if (m2) count = parseInt(m2[1], 10);
    out.push({i: i, name: name, count: count, hp: hp,
              time: q('.prt-remaining-time'), request: q('.txt-request'),
              top: Math.round(r.top), bottom: Math.round(r.bottom)});
  }
  return out;
})()
""".strip()

SCROLL_JS = """
(() => {
  const cards = document.querySelectorAll(__CARD_SEL__);
  const first = cards[0];
  let box = first ? first.parentElement : null;
  while (box && box !== document.documentElement) {
    const st = getComputedStyle(box);
    if ((st.overflowY === 'auto' || st.overflowY === 'scroll')
        && box.scrollHeight - box.clientHeight > 5) break;
    box = box.parentElement;
  }
  if (!box || box === document.documentElement) return {ok: false, reason: 'no scroll box'};
  const before = box.scrollTop;
  __ACTION__
  return {ok: true, before: Math.round(before), after: Math.round(box.scrollTop),
          max: box.scrollHeight - box.clientHeight};
})()
""".strip()

CARD_POINT_JS = """
(() => {
  __HELPERS__
  const cards = document.querySelectorAll(__CARD_SEL__);
  const c = cards[__I__];
  if (!c) return null;
  c.scrollIntoView({block: 'center'});
  const g = c.querySelector(__GAUGE__) || c;
  const r = g.getBoundingClientRect();
  if (r.bottom < 4 || r.top > window.innerHeight - 4) return null;
  if (!__interactable(g)) return null;
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
})()
""".strip()


def _js(template, **kw):
    out = template.replace('__HELPERS__', INTERACTABLE_JS)
    for key, value in kw.items():
        out = out.replace('__%s__' % key.upper(), json.dumps(value, ensure_ascii=False))
    return out


def _jstr(value):
    """放入 Python 字串到 JS 表達式（保留日文，方便看 log）。"""
    return json.dumps(value, ensure_ascii=False)


def list_cards():
    return evaluate(_js(CARDS_JS, raid=CFG['raid'], card_sel=CFG['card_sel'])) or []


def _scroll(action):
    # action 是 JS 語句，不可以 json 編碼（否則會變成一條無作用的字串）
    js = SCROLL_JS.replace('__CARD_SEL__', _jstr(CFG['card_sel'])).replace('__ACTION__', action)
    try:
        return evaluate(js) or {}
    except Exception as e:
        log('scroll 失敗', repr(e))
        return {}


def scroll_top():
    return _scroll('box.scrollTop = 0;')


def scroll_bottom():
    return _scroll('box.scrollTop = box.scrollHeight;')


def scroll_step():
    """向下捲一頁；回傳 scrollTop 有沒有變。"""
    r = _scroll('box.scrollTop = before + Math.round(box.clientHeight * %s);' % CFG['list_scroll_ratio'])
    return bool(r.get('ok')) and r.get('before') != r.get('after')


def click_card(index):
    """把卡片捲到畫面中再點擊（回傳 True 代表點擊到）。"""
    point = evaluate(_js(CARD_POINT_JS, card_sel=CFG['card_sel'], gauge=CFG['gauge_sel'], i=index))
    if not point:
        log('卡片 %d 點不到（捲不進畫面？）' % index)
        return False
    return click_viewport(int(point['x']), int(point['y']))


def ok_cand(v):
    hp, count = v.get('hp'), v.get('count')
    if hp is None or count is None:
        return False
    if count <= 0 or count >= 6:          # 0 或 6/6 滿員都不點擊
        return False
    for max_n, min_hp in CFG['hp_thresholds']:
        if count <= max_n:
            return hp >= min_hp
    return hp >= CFG['hp_thresholds'][-1][1]


def is_priority_candidate(v):
    """1/6 且 HP >= 90% 優先；沒有才使用 ok_cand 原規則。"""
    return v['count'] == 1 and v['hp'] is not None and v['hp'] >= 90


def find_candidate_on_list(max_scrolls=None):
    """由頂掃到底：先選擇任何 1/6 HP90+；沒有就回傳第一個符合原規則的候選。"""
    if max_scrolls is None:
        max_scrolls = CFG['list_scroll_max']
    scroll_top()
    sleep_i(rnd(0.2, 0.4))
    first_normal = None
    last_sig = None
    seen_names = []          # 這輪掃到的卡片名稱（沒有候選時要告訴使用者他看到了什麼）
    for step in range(max_scrolls + 1):
        check_stop()
        cards = list_cards()
        RT.stats(cards_seen=len(cards))
        log('view' if step == 0 else 'view(scroll%d)' % step,
            [(c['i'], c['count'], c['hp'], (c.get('name') or '')[:14]) for c in cards])
        for c in cards:
            name = (c.get('name') or '').strip()
            if name and name not in seen_names:
                seen_names.append(name)
        eligible = [c for c in cards if ok_cand(c)]
        priority = next((c for c in eligible if is_priority_candidate(c)), None)
        if priority:
            return priority
        if first_normal is None and eligible:
            first_normal = eligible[0]
        sig = [(c['i'], c['time'], c['request']) for c in cards]
        if sig == last_sig:          # 捲完都沒有新卡 -> 已經到底，不用再捲
            break
        last_sig = sig
        if step >= max_scrolls:
            break
        if not scroll_step():
            # 捲不動（可能已經到底）：再確認一次是不是真的到底
            before = _scroll('') or {}
            if not before.get('ok') or before.get('after') == before.get('max'):
                break
            scroll_bottom()
        sleep_i(rnd(0.35, 0.6))
    if first_normal is None:
        # 這是全新使用者最常見的「什麼都沒發生」：raid 名稱對不上，或 HP／人數
        # 都不到門檻。把「設定的名字」與「實際看到的名字」一起印出來，才查得下去。
        log('！這輪沒有可打的候選。設定的 Raid 名稱＝%r' % CFG['raid'])
        log('！列表上看到的名稱：%s' % ('、'.join(seen_names[:8]) if seen_names else '(一張卡都沒掃到)'))
        log('！名字對不上就改「Raid 名稱」（控制台 → 設定）；都沒有卡就想一下'
            '「設定4」的列表是不是空的，或 HP 門檻太高。')
    return first_normal


# ===================== 彈窗／返回 =====================
def is_list_screen(txt):
    return all(s in txt for s in ('救援依頼一覧', '新着マルチ', '救援検索'))


def is_max3_dialog(txt):
    """「救援できるマルチバトルは最大3つまでです。」＝同時受注 3 件的上限提示。"""
    t = txt or ''
    return ('最大3つ' in t) or ('最大３つ' in t)


def dismiss_ended_dialog(txt):
    if '終了しているマルチバトル' not in txt:
        return False
    log('ended-raid dialog -> OK, 返回更新列表')
    click_ok()
    sleep_i(rnd(0.4, 0.9))
    return True


def dismiss_max3_dialog(txt):
    """受注上限：點擊 OK、休息一輪，再重新導向到列表 URL。回傳 True 代表已處理。"""
    if not is_max3_dialog(txt):
        return False
    rest = rnd(*CFG['max3_rest'])
    log('max3 dialog -> OK, rest %.0fs' % rest)
    click_ok()
    rest_seconds(rest)
    return_to_list()
    return True


def rest_seconds(seconds, check_every=10.0):
    """可中斷、會倒數、而且會定期檢查驗證頁的長等待（「最大3つ」休息用）。

    舊版是 `time.sleep(175~200)`：那段時間完全無法叫停（UI 按停止要等三分鐘
    才有反應），也完全不檢查驗證頁 —— 偏偏那正是最可能被丟驗證頁的時候
    （閒置、請求量突然下降）。

    這裡每 `check_every` 秒醒一次：更新 UI 的休息倒數、檢查停止旗標，並用一次
    `battle_state()`（10 秒一次，成本可忽略）確認沒有跳出驗證頁。
    回傳 True 代表睡滿，False 代表被「立即停止」打斷。
    """
    total = float(seconds)
    RT.begin_rest(total, until=time.time() + total)
    set_phase('rest')
    log('休息中：%.0f 秒（倒數可以在控制台看；期間每 %.0f 秒確認一次驗證頁）'
        % (total, check_every))
    # 固定分段數（不是「跑到 deadline」）：這樣就算時間被凍結或測試把
    # time.sleep mock 掉，也一定會收斂，不會無限打轉。
    steps = max(1, int(math.ceil(total / max(check_every, 1.0))))
    per = total / steps
    try:
        for i in range(steps):
            if not sleep_i(per):
                return False
            RT.tick_rest(max(0.0, total - per * (i + 1)))
            check_stop()
            if stop_requested():
                log('收到停止要求 -> 中斷休息，直接回列表')
                return False
            try:
                check_challenge(battle_state())
            except CaptchaDetected:
                raise
            except StopRequested:
                raise
            except Exception as e:       # 休息期間讀不到畫面不必當成錯誤
                log('休息期間讀畫面失敗（忽略）', repr(e))
        return True
    finally:
        RT.end_rest()


RESULT_MARKERS = ('QUEST RESULT', '獲得経験値', '獲得アイテム', 'バトルに勝利', '未確認バトルへ')


def is_result_screen(txt, url=None):
    """結算／勝利畫面（URL 一定是 #result_multi/...）。"""
    if url is None:
        try:
            url = page_url()
        except Exception:
            url = ''
    return ('result_multi' in (url or '')) or any(m in (txt or '') for m in RESULT_MARKERS)


def handle_result_screen(txt):
    """勝利／結算畫面：一路點擊 OK，最後點擊「救援依頼一覧へ」返回列表。回傳 True 代表已處理。"""
    if not is_result_screen(txt):
        return False
    log('result screen -> 處理結算')
    set_phase('result')
    for _ in range(12):
        check_stop()
        if click_data_name('救援依頼一覧へ') or click_text('救援依頼一覧へ'):
            sleep_i(rnd(1.5, 2.5))
            return True
        if not click_ok():
            break
        sleep_i(rnd(1.5, 2.5))
        txt = read_text()
        if is_list_screen(txt):
            return True
    log('結算畫面處理完，還沒見到列表 -> navigate 返回列表')
    return return_to_list(skip_result=True)


UNCLAIMED_ITEM_JS = """
(() => {
  __HELPERS__
  const els = document.querySelectorAll('.btn-multi-raid.lis-raid');
  if (!els.length) return null;
  const e = els[0];
  e.scrollIntoView({block: 'center'});
  const r = e.getBoundingClientRect();
  if (r.width < 40 || r.height < 20) return null;
  if (!__interactable(e)) return null;
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          n: els.length, t: (e.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 34)};
})()
""".strip()


def clear_unclaimed(max_items=None):
    """清「未確認バトル」：只要開啟結果頁就已經確認（獎勵會入帳）。

    不清的話累積到 5 件，遊戲就會拒絕參加任何 multi battle
    （彈「未確認バトルを確認して下さい。」）—— 舊版最容易導致帳號被鎖的地方。
    """
    if max_items is None:
        max_items = CFG['unclaimed_max']
    log('清理未確認バトル ...')
    set_phase('unclaimed')
    done = 0
    for _ in range(max_items):
        check_stop()
        if stop_requested():
            log('收到停止要求 -> 中止未確認バトル清理（已清 %d 件）' % done)
            return done
        try:
            if page_url() != CFG['unclaimed_url']:
                cdp_call('Page.navigate', {'url': CFG['unclaimed_url']}, timeout=30)
                sleep_i(rnd(2.5, 3.5))
            item = evaluate(_js(UNCLAIMED_ITEM_JS))
        except CaptchaDetected:
            raise
        except Exception as e:
            log('未確認バトル：讀取失敗', repr(e))
            return done
        if not item:
            log('未確認バトル：清完 ✓（這次清了 %d 件）' % done)
            if LIST_URL and 'unclaimed' in page_url():
                cdp_call('Page.navigate', {'url': LIST_URL}, timeout=30)
                sleep_i(rnd(2.0, 3.0))
            return done
        log('  確認未確認バトル：%s' % item.get('t'))
        click_viewport(int(item['x']), int(item['y']))
        sleep_i(rnd(2.0, 3.0))
        # 結果頁：點擊「救援依頼一覧へ」或者 OK 走完它（點不到也可以，開過就當確認）
        for _ in range(4):
            txt = read_text()
            if 'unclaimed' in page_url():
                break
            if not (is_result_screen(txt) or 'btn-usual-ok' in txt or '報酬' in txt):
                break
            if click_data_name('救援依頼一覧へ') or click_text('救援依頼一覧へ') or click_ok():
                sleep_i(rnd(1.2, 2.0))
                break
            sleep_i(rnd(0.8, 1.5))
        done += 1
    log('未確認バトル：處理了 %d 件（可能還有）' % done)
    return done


def return_to_list(skip_result=False):
    """返回「救援依頼一覧」：navigate 到列表 URL（舊版點擊書籤「本」）。"""
    if not LIST_URL:
        log('！沒有列表 URL，無法返回列表')
        return False
    # 如果現在在結算／勝利畫面，先點擊「救援依頼一覧へ」（不要直接 navigate 離開，會漏掉結算）
    if not skip_result:
        try:
            txt = read_text()
            if is_result_screen(txt, page_url()):
                handle_result_screen(txt)
                if is_list_screen(read_text()):
                    return True
        except CaptchaDetected:
            raise
        except Exception:
            pass
    for attempt in range(3):
        try:
            if page_url() != LIST_URL:
                cdp_call('Page.navigate', {'url': LIST_URL}, timeout=30)
                note('navigate', url=LIST_URL)
            else:
                reload('already on list url')
        except Exception as e:
            log('navigate 失敗', repr(e))
        deadline = time.time() + CFG['list_wait']
        while time.time() < deadline:
            check_stop()
            sleep_i(rnd(0.4, 0.8))
            try:
                if is_list_screen(read_text()):
                    log('back to list (attempt %d)' % (attempt + 1))
                    return True
            except CaptchaDetected:
                raise
            except Exception:
                pass
        log('navigate 完仍未見到列表 (attempt %d)' % (attempt + 1))
    log('！返回列表失敗')
    return False


# ===================== 主流程 =====================
def finish_stop_request():
    """使用者按了「安全停止」：先盡量回到救援依頼一覧再收工。

    在列表頁停手才不會多留一件未確認バトル（那是最容易害自己被封鎖參戰的
    東西）。真的回不去就照樣結束，不硬撐。
    """
    log('收到停止要求 -> 先回到救援依頼一覧再結束')
    try:
        if not is_list_screen(read_text()):
            return_to_list()
    except StopRequested:
        raise
    except Exception as e:
        log('停止收尾失敗（直接結束）', repr(e))
    return True


def run(dry=False):
    global LIST_URL, BATTLES_DONE
    non_list_streak = 0
    error_streak = 0
    offpage_streak = 0
    rebind_fail_streak = 0
    no_cand_streak = 0
    while True:
        try:
            check_stop()                       # 「立即停止」：直接往上拋
            if STOPPED:
                return
            if stop_requested():
                finish_stop_request()
                return
            RT.wait_if_paused()                # 暫停時卡在這裡（每 0.2 秒看一次）
            if stop_requested():
                finish_stop_request()
                return
            if TAB is None or TAB.closed:
                bind(PORT, TARGET_ID)
            if not is_gbf_page():
                offpage_streak += 1
                RT.stats(offpage_streak=offpage_streak)
                log('！現在不是 GBF 分頁（標題／URL 不對）-> 暫停 %d/%d'
                    % (offpage_streak, CFG['max_consecutive_offpage']))
                # 先確認是不是驗證頁：是就立刻停，不要當成暫時性問題無限空轉
                try:
                    check_challenge(battle_state())
                except CaptchaDetected as e:
                    stop_and_capture('分頁不是 GBF，且偵測到驗證跡象：%s' % e, kind='captcha')
                    return
                if offpage_streak >= CFG['max_consecutive_offpage']:
                    stop_and_capture(
                        '連續 %d 次不是 GBF 分頁（可能被登出或被導向其他頁面）' % offpage_streak,
                        kind='offpage')
                    return
                sleep_i(CFG['tab_rebind_wait'])
                bind(PORT, TARGET_ID)
                continue
            offpage_streak = 0
            RT.stats(offpage_streak=0)
            if dry:
                set_phase('list')
                scroll_top()          # 捲回頂端再讀（純 JS，不會移動到滑鼠）
                sleep_i(rnd(0.2, 0.4))
                txt = read_text()
                info = evaluate(VIEWPORT_JS) or {}
                log('title', page_title())
                log('url', page_url())
                log('viewport', viewport(), 'dpr', evaluate('devicePixelRatio'), 'scroll', info)
                log('textlen', len(txt))
                cards = list_cards()
                log('cards', [(c['i'], c['count'], c['hp'], c['time'], c['request'][:12]) for c in cards])
                img = screenshot()
                log('turn_sim', round(turn_sim(img), 3))
                log('is_list_screen', is_list_screen(txt))
                log('refresh at', evaluate(_js(POINT_JS, sel=CFG['refresh_sel'])))
                log('preset4 at', evaluate(_js(POINT_JS, sel=CFG['preset_sel'])))
                img.save(os.path.join(HERE, '_page.png'))
                log('screenshot saved: _page.png', img.size)
                return
            scroll_top()
            sleep_i(rnd(0.1, 0.4))
            txt = read_text()
            if dismiss_ended_dialog(txt):
                continue
            if dismiss_max3_dialog(txt):
                continue
            if '未確認バトルを確認して下さい' in txt:
                log('！遊戲說未確認バトル太多（>=5 就不能參加 raid）-> 點擊 OK 去清')
                click_ok()
                sleep_i(rnd(1.5, 2.5))
                clear_unclaimed()
                continue
            if ('ログインするアカウントを選択してください' in txt) or ('ゲーム初期設定' in txt) \
                    or ('ログイン' in txt and 'キャンセル' in txt):
                log('！！！ 現在是 GBF 登入／帳號選擇畫面 -> 停手，請手動登入一次'
                    '（在彈出的那個 Chrome 視窗登入，之後這個 profile 會記住）')
                raise NeedsLogin('現在是登入／帳號選擇畫面')
            if not is_list_screen(txt):
                if is_result_screen(txt):
                    log('現在在勝利／結算畫面 -> 先走完結算')
                    handle_result_screen(txt)
                    non_list_streak = 0
                    continue
                non_list_streak += 1
                log('not list screen; wait', non_list_streak, txt[:40].replace('\n', ' '))
                if non_list_streak >= 3:
                    log('！連續', non_list_streak, '次不是列表 -> navigate 返回列表')
                    return_to_list()
                    non_list_streak = 0
                    continue
                sleep_i(rnd(0.5, 2.0))
                continue
            non_list_streak = 0
            error_streak = 0            # 確認還好好的在列表頁 -> 斷路器歸零
            set_phase('list')
            RT.stats(error_streak=0)
            if CFG['raid'] not in txt:
                log('list is not on 設定4 -> click 設定4')
                if not click_sel(CFG['preset_sel']):
                    sleep_i(rnd(0.3, 0.8))
                    continue
                sleep_i(rnd(1.0, 2.0))
                txt = read_text()
                if CFG['raid'] not in txt:
                    log('still not シエテＨＬ list -> retry')
                    sleep_i(rnd(0.3, 0.8))
                    continue
            old_txt = txt
            set_phase('refresh')
            click_sel(CFG['refresh_sel'])
            refreshed = False
            dismissed = False
            deadline = time.time() + 6.0
            while time.time() < deadline:
                sleep_i(rnd(0.3, 0.55))
                txt = read_text()
                if dismiss_ended_dialog(txt):
                    dismissed = True
                    break
                if is_max3_dialog(txt):
                    dismiss_max3_dialog(txt)
                    dismissed = True
                    break
                if not txt:
                    continue
                if txt != old_txt:
                    refreshed = True
                    break
            if dismissed:
                continue
            if not refreshed:
                log('list not refreshed within 6s -> retry')
                sleep_i(rnd(0.3, 0.8))
                continue
            sleep_i(rnd(0.35, 0.65))
            set_phase('pick')
            cand = find_candidate_on_list()
            if not cand:
                no_cand_streak += 1
                RT.stats(no_candidate_streak=no_cand_streak)
                if no_cand_streak in (3, 10, 30) or no_cand_streak % 50 == 0:
                    log('！連續 %d 輪都找不到可打的候選 —— 最可能是「Raid 名稱」'
                        '設錯（現在是 %r），或這個列表本來就沒有能打的。' % (no_cand_streak, CFG['raid']))
                continue
            no_cand_streak = 0
            log('CANDIDATE', cand)
            RT.stats(candidate=cand)
            set_phase('party')
            if not click_card(cand['i']):
                sleep_i(rnd(0.3, 0.8))
                continue
            sleep_i(rnd(1.0, 2.0))
            txt = read_text()
            if dismiss_ended_dialog(txt):
                continue
            if dismiss_max3_dialog(txt):
                continue
            if 'サポーター' not in txt:
                if ('参戦人数' in txt) or ('上限' in txt):
                    log('limit dialog (after candidate) -> OK')
                    click_ok()
                    sleep_i(rnd(0.5, 1.5))
                    continue
                sleep_i(rnd(0.5, 1.5))
                txt = read_text()
                if dismiss_ended_dialog(txt):
                    continue
                if dismiss_max3_dialog(txt):
                    continue
                if 'サポーター' not in txt:
                    log('party screen not reached -> retry')
                    continue
            for _ in range(5):
                if 'パーティ編成変更' in txt:
                    log('party change confirm -> OK')
                    click_ok(CFG['party_change_ok'])
                elif 'サポーター' in txt:
                    click_ok(CFG['party_confirm'])
                else:
                    break
                sleep_i(rnd(1.0, 2.0))
                txt = read_text()
                if dismiss_ended_dialog(txt):
                    break
                if is_max3_dialog(txt):
                    dismiss_max3_dialog(txt)
                    break
            if '終了しているマルチバトル' in txt:
                continue
            if ('サポーター' in txt) or ('パーティ編成変更' in txt):
                log('party flow stuck -> 返回列表')
                return_to_list()
                continue
            if dismiss_max3_dialog(txt):
                continue
            if '参戦人数' in txt or '上限' in txt:
                log('limit dialog -> dismiss')
                click_ok(CFG['victory_ok'])
                sleep_i(rnd(0.3, 1.2))
                continue
            # ---- 戰鬥：等 DOM 說「可以出招」-> reload 清入場動畫 -> 點擊 FULL -> 等回合轉 ----
            set_phase('battle')
            st = wait_battle_ready(45)
            if not st:
                log('battle screen not ready in 45s -> continue')
                continue
            log('battle ready (TURN %s)' % st.get('turn'))
            st = reload_and_wait_battle(45)
            if not st:
                log('reload 之後戰鬥畫面未 ready -> continue')
                continue
            turn0 = turn_number(st)
            if random.random() < 0.04:
                d = rnd(0.3, 1.5)
                log('hesitate %.1fs' % d)
                sleep_i(d)
            log('點擊 FULL (TURN %s)' % turn0)
            if not click_full():
                log('找不到 FULL 按鈕 -> 返回列表')
                return_to_list()
                continue
            broke = False
            to_list = True
            battle_start = time.time()
            deadline = battle_start + CFG['battle_turn_wait']
            next_force = battle_start + CFG['anim_skip_after']
            interval = CFG['poll_min']
            polls = 0
            text_reads = 0
            anim_skips = 0
            while True:
                polls += 1
                st = battle_state()
                check_challenge(st)
                # 只有 probe 說「畫面跳出東西」或每 text_every 輪，才做昂貴的 innerText
                txt = None
                if bool(st.get('dialog')) or bool(st.get('result')) \
                        or polls % CFG['text_every'] == 0:
                    text_reads += 1
                    txt = read_text()
                    if dismiss_ended_dialog(txt):
                        broke = True
                        break
                    if is_max3_dialog(txt):
                        dismiss_max3_dialog(txt)
                        broke = True
                        to_list = False
                        break
                    if is_result_screen(txt, st.get('url')):
                        log('勝利／結算畫面 -> 走完它')
                        handle_result_screen(txt)
                        broke = True
                        to_list = False
                        break
                t2 = turn_number(st)
                if t2 is not None and turn0 is not None and t2 != turn0:
                    log('TURN %s -> %s（回合已轉換）' % (turn0, t2))
                    RT.stats(turn=str(t2))
                    broke = True
                    break
                # 回合還沒轉 -> 看看是不是卡在 full-auto 的長動畫上。
                # cutin 是 probe 每一輪就順便拿到的小元素文字（零額外 CDP 呼叫），
                # 比讀整頁 innerText 可靠得多 —— 那個 banner 只出現約 1 秒。
                # 預設開啟（--no-skip-cutin 可關）。
                # ⚠️ reload 之後一定要補按一次 FULL（見下面的 wait_battle_ready +
                # click_full）：reload 會把遊戲退回「等輸入」，不補按的話回合數字
                # 永遠不會動，整場會空轉到 battle_turn_wait 逾時。
                reason = None
                if SKIP_CUTIN:
                    reason = anim_skip_reason(st.get('cutin') or txt, anim_skips,
                                              time.time() - battle_start,
                                              time.time() >= next_force)
                if reason:
                    anim_skips += 1
                    next_force = time.time() + CFG['anim_skip_after']   # 重新上發條
                    log('長動畫跳過：%s -> reload（第 %d/%d 次）'
                        % (reason, anim_skips, CFG['anim_skip_max']))
                    t_reload = time.time()
                    before_doc = document_token()
                    reload('skip long animation')
                    if before_doc is not None:
                        wait_new_document(before_doc, 20.0)
                    # reload 之後遊戲會停在「等輸入」的狀態。不在這裡補按一次 FULL，
                    # 回合數字就永遠不會動，整場會空轉到 battle_turn_wait 逾時 ——
                    # 這才是之前量到「變慢」的原因，不是 reload 本身貴。
                    st2 = wait_battle_ready(CFG['anim_skip_ready_wait'])
                    if st2 and click_full():
                        log('  reload 後補按 FULL（TURN %s），從 reload 起算 %.1fs'
                            % (st2.get('turn'), time.time() - t_reload))
                    else:
                        log('  ！reload 後 %.1fs 內等不到 FULL（沒有補按，會繼續等回合）'
                            % (time.time() - t_reload))
                    interval = CFG['poll_min']          # reload 之後重新加速輪詢
                    continue
                now = time.time()
                if now >= deadline:
                    break
                sleep_i(min(interval, max(0.05, deadline - now)))
                interval = min(interval * CFG['poll_growth'], CFG['poll_max'])
            log('本場輪詢 %d 次（innerText %d 次、長動畫跳過 %d 次）'
                % (polls, text_reads, anim_skips))
            RT.stats(polls_last=polls, text_reads_last=text_reads,
                     anim_skips_last=anim_skips)
            if not broke:
                log('等了 %.0fs 仍未見回合轉換／結算 -> 照樣返回列表' % CFG['battle_turn_wait'])
            if to_list:
                return_to_list()
            BATTLES_DONE += 1
            RT.stats(battles_done=BATTLES_DONE, candidate=None)
            if CFG['unclaimed_every'] and BATTLES_DONE % CFG['unclaimed_every'] == 0:
                log('打了 %d 場 -> 順便清未確認バトル（5 件以上會封鎖參戰）' % BATTLES_DONE)
                clear_unclaimed()
            if MAX_BATTLES and BATTLES_DONE >= MAX_BATTLES:
                log('已達 --max-battles %d -> 正常結束（會走 shutdown 收尾）' % MAX_BATTLES)
                return
        except KeyboardInterrupt:
            print('STOP')
            break
        except StopRequested as e:
            # 「立即停止」：所有等待點都會拋這個，這裡就是它的終點。
            log('已收到立即停止要求（%s）-> 不再送出任何輸入' % e)
            return
        except NeedsLogin:
            # 要人手介入，不是「未預期例外」：直接往上拋給 run_session 決定結束原因
            # （不這樣做的話會被下面的 `except Exception` 當成錯誤重試 8 次）。
            raise
        except CaptchaDetected as e:
            stop_and_capture('偵測到 CAPTCHA／Access Verification：%s' % e, kind='captcha')
            return
        except TabLost as e:
            log('！GBF 分頁連線有問題 -> 重新連線', repr(e))
            sleep_i(rnd(0.5, 1.5))
            try:
                bind(PORT, TARGET_ID)
                rebind_fail_streak = 0
            except Exception as e2:
                rebind_fail_streak += 1
                log('重新連線失敗 (%d/%d)'
                    % (rebind_fail_streak, CFG['max_consecutive_rebind']), repr(e2))
                if rebind_fail_streak >= CFG['max_consecutive_rebind']:
                    stop_and_capture('CDP 重新連線連續失敗 %d 次' % rebind_fail_streak,
                                     kind='disconnect')
                    return
                sleep_i(CFG['tab_rebind_wait'])
        except Exception as e:
            error_streak += 1
            RT.stats(error_streak=error_streak)
            RT.set_error('%r' % (e,))
            log('ERR (%d/%d)' % (error_streak, CFG['max_consecutive_errors']), repr(e))
            if error_streak >= CFG['max_consecutive_errors']:
                stop_and_capture('連續 %d 次未預期錯誤：%r' % (error_streak, e), kind='error')
                return
            sleep_i(rnd(0.5, 2.0))


# ===================== CLI =====================
def read_sticky_port():
    try:
        with open(PORT_FILE, 'r', encoding='utf-8') as f:
            return int(f.read().strip())
    except Exception:
        return None


def write_sticky_port(port):
    try:
        with open(PORT_FILE, 'w', encoding='utf-8') as f:
            f.write(str(port))
    except Exception:
        pass


def existing_port(profile):
    """已經有 Chrome 開著這個 profile？有就回傳它的 debug port（還生存才算）。"""
    for probe in (lambda: cdp.read_active_port(profile),
                  lambda: cdp.find_debug_port_for_profile(profile)):
        try:
            port = probe()
        except Exception:
            port = None
        if port and cdp.port_alive(port):
            return port
    return None


def _opt(opts, key, default=None):
    """同時吃 argparse.Namespace 與 dict（UI 傳進來的是 JSON dict）。"""
    if isinstance(opts, dict):
        return opts.get(key, default)
    return getattr(opts, key, default)


def find_live_port(profile_dir=None):
    """目前活著的 debug port：先看 .debug_port，再掃這個 profile 的 Chrome。"""
    sticky = read_sticky_port()
    if sticky and cdp.port_alive(sticky):
        return sticky
    return existing_port(profile_dir or os.path.join(HERE, 'chrome-profile'))


def chrome_targets(port=None, profile_dir=None):
    """等於 `--check`：列出目前 debug Chrome 的分頁。

    刻意**不會**順手開一個 Chrome（UI 的「連線檢查」按鈕用得到）。
    """
    port = port or find_live_port(profile_dir)
    if not port:
        return {'port': None, 'alive': False, 'targets': []}
    try:
        targets = cdp.list_targets(port)
    except Exception as e:
        return {'port': port, 'alive': False, 'targets': [], 'error': repr(e)}
    return {
        'port': port,
        'alive': True,
        'targets': [{'type': t.get('type'), 'title': t.get('title') or '',
                     'url': t.get('url') or '', 'id': t.get('id')}
                    for t in targets],
    }


def ensure_chrome(opts):
    """回傳 debug port。已經有 debug Chrome 就沿用，沒有就開一個。

    注意：Chrome 由 90 版左右開始**不准用預設 profile 開 remote debugging**
    （會出 "DevTools remote debugging requires a non-default data directory"），
    所以一定要用一個獨立 profile 資料夾（預設 `chrome-profile/`）。
    """
    want_port = _opt(opts, 'port')
    if want_port:
        if not cdp.port_alive(want_port):
            raise SystemExit('port %d 沒有 DevTools 回應（Chrome 有沒有用 --remote-debugging-port 開？）' % want_port)
        return want_port
    sticky = read_sticky_port()
    if sticky and cdp.port_alive(sticky):
        log('沿用上次的 debug Chrome (port %d)' % sticky)
        return sticky
    if _opt(opts, 'no_launch'):
        raise SystemExit('沒有開著的 debug Chrome，而 --no-launch 又不准我開。')
    chrome = _opt(opts, 'chrome') or cdp.find_chrome()
    if not chrome:
        raise SystemExit('找不到 chrome.exe，請用 --chrome 指定路徑。')
    profile = _opt(opts, 'profile_dir') or os.path.join(HERE, 'chrome-profile')
    # 同一個 profile 已經有 Chrome 開著（例如上次關了 console 但 Chrome 沒死）：
    # 再開新 instance 只會交給它，新 port 不會 listen —— 直接使用它的 port。
    active = existing_port(profile)
    if active:
        log('偵測到已經有 Chrome 開著這個 profile -> 直接連線 port %d' % active)
        write_sticky_port(active)
        return active
    port = cdp.free_port()
    log('開 Chrome（隨機 debug port %d，profile：%s）' % (port, profile))
    cdp.launch_chrome(port, profile, url=_opt(opts, 'url') or cdp.DEFAULT_URL, chrome=chrome)
    if not cdp.wait_debug_port(port, timeout=float(_opt(opts, 'launch_timeout') or 45.0)):
        active = existing_port(profile)
        if active:
            log('新 port 沒有 listen，但找到現成的 debug Chrome (%d) -> 使用它' % active)
            write_sticky_port(active)
            return active
        raise SystemExit('等不到 Chrome DevTools（port %d）' % port)
    write_sticky_port(port)
    return port


def shutdown():
    """先斷 WebSocket，再收拾「本次啟動」的 Chrome。

    沿用既有 debug Chrome 的情況（--port、或偵測到同 profile 已經開著）不會動它，
    所以 .debug_port 的沿用流程不受影響。--keep-chrome 可以完全跳過清理。
    """
    global TAB
    if TAB is not None:
        try:
            TAB.close()
        except Exception:
            pass
        TAB = None
    if KEEP_CHROME:
        log('--keep-chrome：保留 debug Chrome（port %s）不關閉' % PORT)
        return
    try:
        if cdp.kill_launched_chrome():
            log('已關閉本次啟動的 Chrome（port %s）' % PORT)
        else:
            log('沒有需要關閉的 Chrome（沿用既有的 instance）')
    except Exception as e:
        log('關閉 Chrome 失敗', repr(e))


def install_signal_handlers():
    """SIGTERM／SIGBREAK 也要能走到 finally，不然 Chrome 會變孤兒。"""
    def _handler(signum, frame):
        raise SystemExit(0)
    for name in ('SIGTERM', 'SIGBREAK', 'SIGHUP'):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handler)
        except Exception:
            pass


# ===================== 設定：讀取／套用 =====================
def load_config(path=None):
    """讀 config.json 並套用到 CFG。回傳 (values, warnings)。"""
    values, warnings = gbf_config.load(path)
    for warning in warnings:
        log('！設定：%s' % warning)
    if values:
        _, errors, _rev = apply_config(values, save=False, path=path)
        if errors:
            log('！設定套用失敗（維持預設值）', errors)
        else:
            log('已載入設定 %s（%d 項自訂）' % (path or gbf_config.config_path(), len(values)))
    else:
        RT.config_changed(RT.config_rev, path=path or gbf_config.config_path())
    return values, warnings


def apply_config(values, save=False, path=None):
    """驗證 + 套用（可選擇寫檔）。回傳 (merged, errors, rev)。

    `CFG` 是**就地**更新（不換掉那個 dict 物件），所以任何已經拿到 CFG 參照的
    程式碼都不會突然看到舊的內容。`RT.config_rev` 每次 +1，讓 PROBE_JS 快取
    失效，同時也是 UI 用來判斷「設定有沒有換過」的依據。
    """
    merged, errors = gbf_config.validate(values, base=CFG)
    if errors:
        return None, errors, RT.config_rev
    try:
        new_cfg = gbf_config.to_cfg(merged)
    except Exception as e:
        return None, {'__cfg__': repr(e)}, RT.config_rev
    CFG.clear()
    CFG.update(new_cfg)
    _PROBE_CACHE.clear()
    rev = RT.config_rev + 1
    if save:
        try:
            gbf_config.save(merged, path)
        except Exception as e:
            RT.config_changed(rev, path=path or gbf_config.config_path())
            return merged, {'__file__': repr(e)}, rev
    RT.config_changed(rev, path=path or gbf_config.config_path())
    return merged, None, rev


# ===================== 一次完整的執行（CLI 與 Web UI 共用）=====================
SESSION_DEFAULTS = {
    'port': None, 'chrome': None, 'profile_dir': None, 'url': None,
    'list_url': None, 'no_launch': False, 'launch_timeout': 45.0,
    'dry': False, 'no_cleanup': False, 'keep_chrome': False,
    'notify': False, 'max_battles': 0, 'skip_cutin': True,
}


def session_options(values=None):
    """把使用者給的參數補齊成一份完整的執行選項（UI 與 CLI 共用同一份定義）。"""
    out = dict(SESSION_DEFAULTS)
    for key, value in (values or {}).items():
        if key in out:
            out[key] = value
    try:
        out['port'] = int(out['port']) if out['port'] else None
    except (TypeError, ValueError):
        out['port'] = None
    try:
        out['max_battles'] = max(0, int(out['max_battles'] or 0))
    except (TypeError, ValueError):
        out['max_battles'] = 0
    try:
        out['launch_timeout'] = float(out['launch_timeout'] or 45.0)
    except (TypeError, ValueError):
        out['launch_timeout'] = 45.0
    for key in ('dry', 'no_cleanup', 'keep_chrome', 'notify', 'skip_cutin', 'no_launch'):
        out[key] = bool(out[key])
    return out


def run_session(opts=None):
    """跑一次完整的自動刷本（命令列與 Web UI 共用的入口）。回傳結束原因字串。

    所有例外都會在這裡被收斂成「安全停止 + 案發現場」，不會丟回 UI 的執行緒
    —— UI 需要的是「結束原因」，不是 traceback。
    """
    global PORT, LIST_URL, TARGET_ID, KEEP_CHROME, MAX_BATTLES, SKIP_CUTIN
    global STOPPED, BATTLES_DONE

    o = session_options(opts)
    STOPPED = False
    BATTLES_DONE = 0
    SKIP_CUTIN = o['skip_cutin']
    KEEP_CHROME = o['keep_chrome']
    MAX_BATTLES = o['max_battles']
    CFG['notify_popup'] = o['notify']
    RT.clear_stop()
    RT.set_options(o)
    RT.session_start(o)
    profile = o['profile_dir'] or os.path.join(HERE, 'chrome-profile')
    reason = '正常結束'
    abnormal = False        # 非使用者意願的結束（例外、驗證頁、連線失效）→ phase=error
    end_phase = None        # 有指定就用它（例如 needs_login），否則照 abnormal 決定
    set_phase('chrome')
    try:
        PORT = ensure_chrome(o)
        RT.set_chrome(port=PORT, profile=profile, connected=False)
        bind(PORT)
        RT.set_chrome(connected=True)
        log('connected target', TARGET_ID, page_title(), page_url())

        if o['list_url']:
            LIST_URL = o['list_url']
        if not LIST_URL:
            LIST_URL = cdp.find_bookmark_url('本', profile)
            if LIST_URL:
                log('列表 URL（書籤「本」）', LIST_URL)
        if not LIST_URL:
            try:
                if is_list_screen(read_text()):
                    LIST_URL = page_url()
                    log('列表 URL（啟動時那頁）', LIST_URL)
            except CaptchaDetected as e:
                stop_and_capture('啟動時偵測到驗證頁：%s' % e, kind='captcha')
                return '啟動時偵測到驗證頁'
            except Exception:
                pass
        if not LIST_URL and CFG['fallback_list_url']:
            # 全新下載的人沒有書籤「本」、啟動時也不在列表頁 —— 以前的結果是
            # 「永遠回不去列表」的無限空轉。這裡退回遊戲自己的救援依頼一覧網址。
            LIST_URL = CFG['fallback_list_url']
            log('列表 URL（書籤「本」與啟動那頁都不是列表 -> 用設定裡的後備值）', LIST_URL)
            log('  這個網址不對的話：控制台「設定」→「後備列表網址」，或命令列 --list-url。')

        if not o['no_cleanup'] and not o['dry']:
            set_phase('cleanup')
            try:
                clear_unclaimed()
            except CaptchaDetected as e:
                stop_and_capture('開場清理未確認バトル時偵測到驗證頁：%s' % e, kind='captcha')
                return '開場清理時偵測到驗證頁'
            except StopRequested:
                raise
            except Exception as e:
                log('開場清未確認バトル失敗', repr(e))

        run(dry=o['dry'])
    except StopRequested as e:
        reason = '使用者要求立即停止'
        log('停止：%s' % e)
    except CaptchaDetected as e:
        stop_and_capture('偵測到 CAPTCHA／Access Verification：%s' % e, kind='captcha')
        reason = '偵測到 CAPTCHA／Access Verification'
        abnormal = True
    except TabLost as e:
        stop_and_capture('GBF 分頁／CDP 連線失效：%r' % (e,), kind='disconnect')
        reason = 'CDP 連線失效'
        abnormal = True
    except SystemExit as e:
        reason = '結束：%s' % (e,)
        log('！ %s' % (e,))
        abnormal = True
    except NeedsLogin as e:
        reason = '需要手動登入一次：在 GBF 那個 Chrome 視窗登入後，再按「開始」'
        end_phase = 'needs_login'
        log('！ %s（%s）' % (reason, e))
    except KeyboardInterrupt:
        reason = '使用者中斷（Ctrl+C）'
        log('收到 Ctrl+C -> 收尾')
    except Exception as e:
        log('ERR 未預期例外', repr(e))
        RT.set_error(repr(e))
        reason = '未預期例外：%r' % (e,)
        abnormal = True
    finally:
        mode = RT.stop_mode
        if mode and not STOPPED:
            reason = '使用者安全停止' if mode == 'safe' else '使用者立即停止'
            try:
                stop_and_capture(reason, kind='user', capture=False)
            except Exception as e:
                log('寫入停止記錄失敗', repr(e))
        try:
            shutdown()
        except Exception as e:
            log('收尾失敗', repr(e))
        RT.session_finish(reason, phase=end_phase or
                          ('error' if (abnormal or STOPPED) else 'stopped'))
        log('本次執行結束：%s（已打 %d 場）' % (reason, BATTLES_DONE))
    return reason


def main():
    parser = argparse.ArgumentParser(description='GBF 自動刷本（CDP 版：不搶滑鼠、不搶 foreground）')
    parser.add_argument('--port', type=int, help='連線到已經開著的 debug port（不開新 Chrome）')
    parser.add_argument('--chrome', help='chrome.exe 路徑')
    parser.add_argument('--profile-dir', help='Chrome user-data-dir（預設 ./chrome-profile）')
    parser.add_argument('--url', default=cdp.DEFAULT_URL, help='要開啟的遊戲網址')
    parser.add_argument('--list-url', help='「救援依頼一覧」URL（不指定就自動找書籤「本」或沿用啟動時那頁）')
    parser.add_argument('--no-launch', action='store_true', help='不准自動開 Chrome')
    parser.add_argument('--launch-timeout', type=float, default=45.0)
    parser.add_argument('--dry', action='store_true', help='只讀畫面印狀態，不送任何輸入')
    parser.add_argument('--check', action='store_true', help='只列出 Chrome 分頁然後離開')
    parser.add_argument('--no-cleanup', action='store_true', help='開場不清未確認バトル')
    parser.add_argument('--keep-chrome', action='store_true',
                        help='結束時保留 debug Chrome（預設只關閉「本次啟動」的那一個）')
    parser.add_argument('--notify', action='store_true',
                        help='安全停止時額外跳 MessageBox 通知（預設只有音效＋console）')
    parser.add_argument('--max-battles', type=int, default=0,
                        help='打到這麼多場就正常結束（0 = 不限；做有界測試用）')
    parser.add_argument('--no-skip-cutin', action='store_true',
                        help='關閉長動畫跳過（預設會偵測到 cut-in 就 reload）')
    parser.add_argument('--config', help='設定檔路徑（預設 ./config.json；不存在就用內建預設值）')
    args = parser.parse_args()

    install_signal_handlers()
    opts = dict(vars(args))
    opts['skip_cutin'] = not opts.pop('no_skip_cutin', False)
    load_config(args.config)

    if args.check:
        info = chrome_targets(port=args.port, profile_dir=args.profile_dir)
        if not info['alive']:
            print(info.get('error') or '沒有偵測到活著的 debug Chrome（這不會順手幫你開一個）')
        for t in info['targets']:
            print('%-8s %s | %s' % (t['type'], t['title'][:40], t['url'][:70]))
        return

    run_session(opts)


if __name__ == '__main__':
    main()
