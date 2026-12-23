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
import os
import random
import re
import sys
import time

import numpy as np
from PIL import Image

import cdp

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(HERE, 'gbf_cdp.log')
PORT_FILE = os.path.join(HERE, '.debug_port')
_REF_IMG = Image.open(os.path.join(HERE, 'ref_turn1.png')).convert('L')
REF = np.asarray(_REF_IMG, dtype=float).ravel()
REF_NORM = (REF - REF.mean()) / (REF.std() + 1e-6)
REF_SHAPE = _REF_IMG.size      # ref_turn1.png 的 (w, h)

# ===================== 可調設定 =====================
CFG = {
    'raid': 'シエテＨＬ',
    'url_marker': 'granbluefantasy',
    'title_markers': ('グランブルー', 'Granblue Fantasy', 'Granblue'),

    # ---- 救援一覧（全部 DOM 定位，不靠座標）----
    'card_sel': 'div.btn-multi-raid',
    'gauge_sel': '.prt-raid-gauge',
    'refresh_sel': '.btn-search-refresh',
    'preset_sel': '.btn-search-switch.slot4',     # 設定4 = シエテＨＬ
    'list_scroll_max': 8,                          # 最多捲動幾次找候選
    'list_scroll_ratio': 0.85,
    'hp_thresholds': ((2, 50), (4, 70), (99, 90)),  # (人數上限, 最低 HP%)

    # ---- 戰鬥／彈窗（canvas，viewport CSS px；有 DOM 文字的會優先以文字點擊）----
    'full_attack': (124, 415),        # 戰鬥：FULL 按鈕座標（實測）；有 .btn-auto 時優先 DOM
    'full_attack_sel': '.btn-auto',
    'ok_sel': '.btn-usual-ok',        # GBF 標準 OK 按鈕
    'close_sel': '.btn-usual-close',  # GBF 標準 閉じる 按鈕
    'party_confirm': (413, 756),      # サポーター畫面 OK
    'party_change_ok': (410, 548),    # パーティ編成変更 confirm OK
    'victory_ok': (302, 472),         # バトルに勝利 OK
    'exp_ok': (300, 617),             # 獲得経験値 OK
    'mission_close': (297, 658),      # ミッション達成 閉じる
    'treasure_close': (158, 589),     # トレジャーアビリティ 閉じる
    'turn_crop': (150, 2, 218, 24),   # TURN1 模板位置（viewport CSS，實測）
    'turn_ready_sim': 0.95,
    'turn_changed_sim': 0.85,

    # ---- 節奏 ----
    'battle_turn_wait': 90.0,         # 點擊 FULL 之後等幾秒（full-auto 出招實測要 ~15s）
    'unknown_screen_limit': 15,
    'captcha_markers': ('access verification', 'enter the verification below',
                        'enter verification here', 'captcha'),
    'list_wait': 20.0,
    'tab_rebind_wait': 3.0,
    'max3_rest': (175.0, 200.0),      # 「最大3つ」上限提示後休息幾秒
    # 未確認バトル：遊戲寫明 5 件以上就不能參加 multi battle。
    # 進入 raid 打過之後離開，raid 之後結束就會變成「未確認」，所以要定期清理。
    'unclaimed_url': 'https://game.granbluefantasy.jp/#quest/assist/unclaimed',
    'unclaimed_every': 2,             # 每打多少場清一次未確認バトル
    'unclaimed_max': 20,              # 一次最多清多少件
}

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


class CaptchaDetected(Exception):
    """Access Verification 出現：一定要立即停止 input，交回人手。"""


class TabLost(Exception):
    """GBF 分頁／CDP 連線不見了。"""


TAB = None          # cdp.CDP 連線
TARGET_ID = None    # 目前連線的 target id
LIST_URL = None     # 返回列表要 navigate 到哪裡
PORT = None
_MOUSE = [300, 300]   # 上次送出到頁面的 hover 位置（CDP 讀不到真實 hover，所以自己記錄）
_VP = [None]


def log(*a):
    line = time.strftime('%H:%M:%S') + ' ' + ' '.join(str(x) for x in a)
    print(line, flush=True)
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


# ===================== 模擬真人隨機性 =====================
def rnd(a, b):
    return random.uniform(a, b)


def pause(base, var=0.25, lo=0.02):
    time.sleep(max(lo, base * random.uniform(1 - var, 1 + var)))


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
    try:
        return TAB.evaluate('location.href') or ''
    except Exception as e:
        raise TabLost('讀 location.href 失敗：%r' % (e,))


def page_title():
    try:
        return TAB.evaluate('document.title') or ''
    except Exception as e:
        raise TabLost('讀 document.title 失敗：%r' % (e,))


def is_gbf_page():
    """GBF 分頁還在嗎？標題／URL 對不上就當作不是（例如 CAPTCHA 頁會變成英文標題）。"""
    try:
        url = page_url()
        title = page_title()
    except TabLost:
        return False
    if CFG['url_marker'] and CFG['url_marker'] not in url:
        return False
    return any(m in title for m in CFG['title_markers'])


# ===================== 畫面：文字／截圖 =====================
def captcha_present(txt):
    t = (txt or '').lower()
    return any(m in t for m in CFG['captcha_markers'])


def handle_captcha_stop():
    log('！！！ CAPTCHA / Access Verification 出現 -> 立即停止，不會再送出任何輸入。請手動完成驗證，之後自行重新啟動。')
    try:
        screenshot().save(os.path.join(HERE, 'captcha_stop.png'))
        log('captcha screenshot saved: captcha_stop.png')
    except Exception as e:
        log('captcha screenshot failed', repr(e))


def read_text():
    txt = evaluate('document.body ? document.body.innerText : ""') or ''
    if captcha_present(txt):
        raise CaptchaDetected('Access Verification')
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


# 戰鬥畫面狀態：全部由 DOM 讀取，不靠看圖
# - #js-turn-num-count 裡面的 num-infoN 就是現在第幾回合（實測 TURN1 -> num-info1，TURN2 -> num-info2）
# - .btn-auto 出現 = 戰鬥畫面已經收到指令（可以點擊 FULL）
BATTLE_JS = """
(() => {
  const q = s => document.querySelector(s);
  const digits = Array.prototype.map.call(
      document.querySelectorAll('#js-turn-num-count > div'), function (e) {
        const m = /num-info(\\d)/.exec(e.className || '');
        return m ? m[1] : '';
      }).join('');
  const btn = q(__AUTO_SEL__);
  let ready = false;
  if (btn) {
    const st = getComputedStyle(btn);
    ready = st.display !== 'none' && st.visibility !== 'hidden';
  }
  return {
    turn: digits || null,
    ready: ready,
    boss_hp: (q('.txt-gauge-value') || {}).textContent || null,
    in_battle: !!(q('.cnt-raid') || q('.prt-command')),
  };
})()
""".strip()


def battle_state():
    try:
        return evaluate(BATTLE_JS.replace('__AUTO_SEL__', _jstr(CFG['full_attack_sel']))) or {}
    except Exception as e:
        log('讀戰鬥狀態失敗', repr(e))
        return {}


def turn_number(state=None):
    """現在第幾回合（讀 DOM）；讀不到回傳 None。"""
    st = state if state is not None else battle_state()
    try:
        return int(st.get('turn'))
    except (TypeError, ValueError):
        return None


def wait_battle_ready(timeout=45.0):
    """等戰鬥畫面出現 FULL 按鈕（＝可以輸入指令），順便取得回合數。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = battle_state()
        if st.get('ready') and turn_number(st) is not None:
            return st
        time.sleep(0.5)
    return None


def reload_and_wait_battle(timeout=45.0):
    """reload 之後要等**新 document** 真的載入了，否則會點擊到舊 DOM（點不到 FULL）。

    做法：reload 前設定一個 window 變數，reload 後見到它消失就代表新 document 已經到達。
    """
    try:
        evaluate('window.__gbfReloadMark = 1')
    except Exception:
        pass
    reload('battle reset')
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.4)
        try:
            if evaluate('window.__gbfReloadMark === undefined') is True:
                break
        except Exception:
            pass
    return wait_battle_ready(timeout)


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
        time.sleep(rnd(0.004, 0.012))
    _dispatch('mouseMoved', tx, ty, 0)
    _MOUSE[0], _MOUSE[1] = tx, ty


def click_viewport(tx, ty, jit=4):
    """viewport CSS 座標 click 一下。不需要 foreground，不會搶你的游標。"""
    if not is_gbf_page():
        log('！現在不是 GBF 分頁 -> 不點擊')
        return False
    width, height = viewport()
    tx += random.randint(-jit, jit)
    ty += random.randint(-jit, jit)
    tx = min(max(tx, 2), max(2, width - 3))
    ty = min(max(ty, 2), max(2, height - 3))
    mouse_move(tx, ty)
    time.sleep(rnd(0.05, 0.20))
    if not is_gbf_page():
        log('！點擊前分頁已經不是 GBF -> 不點擊')
        return False
    _dispatch('mousePressed', tx, ty, 1, 'left', 1)
    time.sleep(rnd(0.03, 0.08))
    _dispatch('mouseReleased', tx, ty, 0, 'left', 1)
    time.sleep(rnd(0.02, 0.06))
    return True


FIND_JS = """
(() => {
  const want = __WANT__;
  const nodes = document.querySelectorAll('a,button,input,div,span,li,p,label');
  let best = null, bestArea = Infinity;
  for (const el of nodes) {
    if ((el.textContent || '').trim() !== want) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 1 || r.height <= 1) continue;
    if (r.bottom < 0 || r.top > window.innerHeight) continue;
    const area = r.width * r.height;
    if (area < bestArea) { bestArea = area; best = r; }
  }
  if (!best) return null;
  return {x: Math.round(best.left + best.width / 2), y: Math.round(best.top + best.height / 2)};
})()
""".strip()

POINT_JS = """
(() => {
  const el = document.querySelector(__SEL__);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  if (r.width < 2 || r.height < 2) return null;
  if (r.bottom < 0 || r.top > window.innerHeight) return null;
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
})()
""".strip()


def click_text(name, jit=2):
    """用文字找按鈕，再用真 CDP click 點擊（不使用 element.click()，避免 isTrusted=false）。"""
    try:
        point = evaluate(FIND_JS.replace('__WANT__', _jstr(name)))
    except Exception as e:
        log('click_text 找不到', name, repr(e))
        return False
    if not point:
        log('click_text：畫面沒有「%s」' % name)
        return False
    return click_viewport(int(point['x']), int(point['y']), jit)


def click_sel(selector, jit=3):
    """用 CSS selector 找按鈕再點擊（不靠座標）。"""
    point = evaluate(POINT_JS.replace('__SEL__', _jstr(selector)))
    if not point:
        log('click_sel：找不到 %s' % selector)
        return False
    return click_viewport(int(point['x']), int(point['y']), jit)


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
    log(tag, '-> Page.reload')
    return True


# ===================== 救援一覧：DOM 讀取／捲動 =====================
CARDS_JS = """
(() => {
  const RAID = __RAID__;
  const out = [];
  const cards = document.querySelectorAll(__CARD_SEL__);
  for (let i = 0; i < cards.length; i++) {
    const c = cards[i], r = c.getBoundingClientRect();
    if (r.width < 40 || r.height < 30) continue;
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
  const cards = document.querySelectorAll(__CARD_SEL__);
  const c = cards[__I__];
  if (!c) return null;
  c.scrollIntoView({block: 'center'});
  const g = c.querySelector(__GAUGE__) || c;
  const r = g.getBoundingClientRect();
  if (r.bottom < 4 || r.top > window.innerHeight - 4) return null;
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
})()
""".strip()


def _js(template, **kw):
    out = template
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
    time.sleep(rnd(0.2, 0.4))
    first_normal = None
    last_sig = None
    for step in range(max_scrolls + 1):
        cards = list_cards()
        log('view' if step == 0 else 'view(scroll%d)' % step,
            [(c['i'], c['count'], c['hp'], c['request']) for c in cards])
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
        time.sleep(rnd(0.35, 0.6))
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
    time.sleep(rnd(0.4, 0.9))
    return True


def dismiss_max3_dialog(txt):
    """受注上限：點擊 OK、休息一輪，再重新導向到列表 URL。回傳 True 代表已處理。"""
    if not is_max3_dialog(txt):
        return False
    rest = rnd(*CFG['max3_rest'])
    log('max3 dialog -> OK, rest %.0fs' % rest)
    click_ok()
    time.sleep(rest)
    return_to_list()
    return True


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
    for _ in range(12):
        if click_data_name('救援依頼一覧へ') or click_text('救援依頼一覧へ'):
            time.sleep(rnd(1.5, 2.5))
            return True
        if not click_ok():
            break
        time.sleep(rnd(1.5, 2.5))
        txt = read_text()
        if is_list_screen(txt):
            return True
    log('結算畫面處理完，還沒見到列表 -> navigate 返回列表')
    return return_to_list(skip_result=True)


UNCLAIMED_ITEM_JS = """
(() => {
  const els = document.querySelectorAll('.btn-multi-raid.lis-raid');
  if (!els.length) return null;
  const e = els[0];
  e.scrollIntoView({block: 'center'});
  const r = e.getBoundingClientRect();
  if (r.width < 40 || r.height < 20) return null;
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
    done = 0
    for _ in range(max_items):
        try:
            if page_url() != CFG['unclaimed_url']:
                cdp_call('Page.navigate', {'url': CFG['unclaimed_url']}, timeout=30)
                time.sleep(rnd(2.5, 3.5))
            item = evaluate(UNCLAIMED_ITEM_JS)
        except CaptchaDetected:
            raise
        except Exception as e:
            log('未確認バトル：讀取失敗', repr(e))
            return done
        if not item:
            log('未確認バトル：清完 ✓（這次清了 %d 件）' % done)
            if LIST_URL and 'unclaimed' in page_url():
                cdp_call('Page.navigate', {'url': LIST_URL}, timeout=30)
                time.sleep(rnd(2.0, 3.0))
            return done
        log('  確認未確認バトル：%s' % item.get('t'))
        click_viewport(int(item['x']), int(item['y']))
        time.sleep(rnd(2.0, 3.0))
        # 結果頁：點擊「救援依頼一覧へ」或者 OK 走完它（點不到也可以，開過就當確認）
        for _ in range(4):
            txt = read_text()
            if 'unclaimed' in page_url():
                break
            if not (is_result_screen(txt) or 'btn-usual-ok' in txt or '報酬' in txt):
                break
            if click_data_name('救援依頼一覧へ') or click_text('救援依頼一覧へ') or click_ok():
                time.sleep(rnd(1.2, 2.0))
                break
            time.sleep(rnd(0.8, 1.5))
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
            else:
                reload('already on list url')
        except Exception as e:
            log('navigate 失敗', repr(e))
        deadline = time.time() + CFG['list_wait']
        while time.time() < deadline:
            time.sleep(rnd(0.4, 0.8))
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
def run(dry=False):
    global LIST_URL
    non_list_streak = 0
    battles_done = 0
    while True:
        try:
            if TAB is None or TAB.closed:
                bind(PORT, TARGET_ID)
            if not is_gbf_page():
                log('！現在不是 GBF 分頁（標題／URL 不對）-> 暫停')
                time.sleep(CFG['tab_rebind_wait'])
                bind(PORT, TARGET_ID)
                continue
            if dry:
                scroll_top()          # 捲回頂端再讀（純 JS，不會移動到滑鼠）
                time.sleep(rnd(0.2, 0.4))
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
                log('refresh at', evaluate(POINT_JS.replace('__SEL__', _jstr(CFG['refresh_sel']))))
                log('preset4 at', evaluate(POINT_JS.replace('__SEL__', _jstr(CFG['preset_sel']))))
                img.save(os.path.join(HERE, '_page.png'))
                log('screenshot saved: _page.png', img.size)
                return
            scroll_top()
            time.sleep(rnd(0.1, 0.4))
            txt = read_text()
            if dismiss_ended_dialog(txt):
                continue
            if dismiss_max3_dialog(txt):
                continue
            if '未確認バトルを確認して下さい' in txt:
                log('！遊戲說未確認バトル太多（>=5 就不能參加 raid）-> 點擊 OK 去清')
                click_ok()
                time.sleep(rnd(1.5, 2.5))
                clear_unclaimed()
                continue
            if ('ログインするアカウントを選択してください' in txt) or ('ゲーム初期設定' in txt) \
                    or ('ログイン' in txt and 'キャンセル' in txt):
                log('！！！ 現在是 GBF 登入／帳號選擇畫面 -> 停手，請手動登入一次'
                    '（在彈出的那個 Chrome 視窗登入，之後這個 profile 會記住）')
                return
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
                time.sleep(rnd(0.5, 2.0))
                continue
            non_list_streak = 0
            if CFG['raid'] not in txt:
                log('list is not on 設定4 -> click 設定4')
                if not click_sel(CFG['preset_sel']):
                    time.sleep(rnd(0.3, 0.8))
                    continue
                time.sleep(rnd(1.0, 2.0))
                txt = read_text()
                if CFG['raid'] not in txt:
                    log('still not シエテＨＬ list -> retry')
                    time.sleep(rnd(0.3, 0.8))
                    continue
            old_txt = txt
            click_sel(CFG['refresh_sel'])
            refreshed = False
            dismissed = False
            deadline = time.time() + 6.0
            while time.time() < deadline:
                time.sleep(rnd(0.3, 0.55))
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
                time.sleep(rnd(0.3, 0.8))
                continue
            time.sleep(rnd(0.35, 0.65))
            cand = find_candidate_on_list()
            if not cand:
                continue
            log('CANDIDATE', cand)
            if not click_card(cand['i']):
                time.sleep(rnd(0.3, 0.8))
                continue
            time.sleep(rnd(1.0, 2.0))
            txt = read_text()
            if dismiss_ended_dialog(txt):
                continue
            if dismiss_max3_dialog(txt):
                continue
            if 'サポーター' not in txt:
                if ('参戦人数' in txt) or ('上限' in txt):
                    log('limit dialog (after candidate) -> OK')
                    click_ok()
                    time.sleep(rnd(0.5, 1.5))
                    continue
                time.sleep(rnd(0.5, 1.5))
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
                time.sleep(rnd(1.0, 2.0))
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
                time.sleep(rnd(0.3, 1.2))
                continue
            # ---- 戰鬥：等 DOM 說「可以出招」-> reload 清入場動畫 -> 點擊 FULL -> 等回合轉 ----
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
                time.sleep(d)
            log('點擊 FULL (TURN %s)' % turn0)
            if not click_full():
                log('找不到 FULL 按鈕 -> 返回列表')
                return_to_list()
                continue
            broke = False
            to_list = True
            deadline = time.time() + CFG['battle_turn_wait']
            while time.time() < deadline:
                time.sleep(rnd(0.4, 0.7))
                txt = read_text()
                if dismiss_ended_dialog(txt):
                    broke = True
                    break
                if is_max3_dialog(txt):
                    dismiss_max3_dialog(txt)
                    broke = True
                    to_list = False
                    break
                if is_result_screen(txt):
                    log('勝利／結算畫面 -> 走完它')
                    handle_result_screen(txt)
                    broke = True
                    to_list = False
                    break
                t2 = turn_number()
                if t2 is not None and turn0 is not None and t2 != turn0:
                    log('TURN %s -> %s（回合已轉換）' % (turn0, t2))
                    broke = True
                    break
            if not broke:
                log('等了 %.0fs 仍未見回合轉換／結算 -> 照樣返回列表' % CFG['battle_turn_wait'])
            if to_list:
                return_to_list()
            battles_done += 1
            if CFG['unclaimed_every'] and battles_done % CFG['unclaimed_every'] == 0:
                log('打了 %d 場 -> 順便清未確認バトル（5 件以上會封鎖參戰）' % battles_done)
                clear_unclaimed()
        except KeyboardInterrupt:
            print('STOP')
            break
        except CaptchaDetected:
            handle_captcha_stop()
            return
        except TabLost as e:
            log('！GBF 分頁連線有問題 -> 重新連線', repr(e))
            time.sleep(rnd(0.5, 1.5))
            try:
                bind(PORT, TARGET_ID)
            except Exception as e2:
                log('重新連線失敗', repr(e2))
                time.sleep(CFG['tab_rebind_wait'])
        except Exception as e:
            log('ERR', repr(e))
            time.sleep(rnd(0.5, 2.0))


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


def ensure_chrome(args):
    """回傳 debug port。已經有 debug Chrome 就沿用，沒有就開一個。

    注意：Chrome 由 90 版左右開始**不准用預設 profile 開 remote debugging**
    （會出 "DevTools remote debugging requires a non-default data directory"），
    所以一定要用一個獨立 profile 資料夾（預設 `chrome-profile/`）。
    """
    if args.port:
        if not cdp.port_alive(args.port):
            raise SystemExit('port %d 沒有 DevTools 回應（Chrome 有沒有用 --remote-debugging-port 開？）' % args.port)
        return args.port
    sticky = read_sticky_port()
    if sticky and cdp.port_alive(sticky):
        log('沿用上次的 debug Chrome (port %d)' % sticky)
        return sticky
    if args.no_launch:
        raise SystemExit('沒有開著的 debug Chrome，而 --no-launch 又不准我開。')
    chrome = args.chrome or cdp.find_chrome()
    if not chrome:
        raise SystemExit('找不到 chrome.exe，請用 --chrome 指定路徑。')
    profile = args.profile_dir or os.path.join(HERE, 'chrome-profile')
    # 同一個 profile 已經有 Chrome 開著（例如上次關了 console 但 Chrome 沒死）：
    # 再開新 instance 只會交給它，新 port 不會 listen —— 直接使用它的 port。
    active = existing_port(profile)
    if active:
        log('偵測到已經有 Chrome 開著這個 profile -> 直接連線 port %d' % active)
        write_sticky_port(active)
        return active
    port = cdp.free_port()
    log('開 Chrome（隨機 debug port %d，profile：%s）' % (port, profile))
    cdp.launch_chrome(port, profile, url=args.url, chrome=chrome)
    if not cdp.wait_debug_port(port, timeout=args.launch_timeout):
        active = existing_port(profile)
        if active:
            log('新 port 沒有 listen，但找到現成的 debug Chrome (%d) -> 使用它' % active)
            write_sticky_port(active)
            return active
        raise SystemExit('等不到 Chrome DevTools（port %d）' % port)
    write_sticky_port(port)
    return port


def main():
    global PORT, LIST_URL, TARGET_ID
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
    args = parser.parse_args()

    port = ensure_chrome(args)
    PORT = port

    if args.check:
        for t in cdp.list_targets(port):
            print('%-8s %s | %s' % (t.get('type'), (t.get('title') or '')[:40], (t.get('url') or '')[:70]))
        return

    bind(port)
    log('connected target', TARGET_ID, page_title(), page_url())

    profile = args.profile_dir or os.path.join(HERE, 'chrome-profile')
    if args.list_url:
        LIST_URL = args.list_url
    if not LIST_URL:
        LIST_URL = cdp.find_bookmark_url('本', profile)
        if LIST_URL:
            log('列表 URL（書籤「本」）', LIST_URL)
    if not LIST_URL:
        try:
            if is_list_screen(read_text()):
                LIST_URL = page_url()
                log('列表 URL（啟動時那頁）', LIST_URL)
        except Exception:
            pass

    if not args.no_cleanup and not args.dry:
        try:
            clear_unclaimed()
        except CaptchaDetected:
            handle_captcha_stop()
            return
        except Exception as e:
            log('開場清未確認バトル失敗', repr(e))

    try:
        run(dry=args.dry)
    finally:
        if TAB is not None:
            TAB.close()


if __name__ == '__main__':
    main()
