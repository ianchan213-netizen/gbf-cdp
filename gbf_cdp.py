# -*- coding: utf-8 -*-
"""GBF 自動刷本 —— CDP 版（唔搶滑鼠、唔搶 foreground）。

同 gbf-auto 完全獨立嘅另一份實作，兩邊可以分開跑（但唔好同時開，會互相打架）。

做法：
- 輸入：CDP `Input.dispatchMouseEvent`（頁面收到嘅係 isTrusted 真事件，
  但**唔會郁你部機嘅實體游標**、唔需要前景窗）
- 讀文字／座標：`Runtime.evaluate` 讀 `innerText` 同 `getBoundingClientRect()`
  （快過 PowerShell UIA 好多；而且唔會 `Runtime.enable`，避開經典 CDP 偵測）
- 睇畫面：`Page.captureScreenshot`（唔用 ImageGrab 影屏幕）
- 更新頁面：`Page.reload`；返列表：`Page.navigate`（舊版係撳 F5／書籤「本」）

座標系：CFG 沿用 gbf-auto 校好嘅「視窗相對」座標，
送出前減 `CFG['page_top']` 轉做網頁 viewport 座標。
Chrome 視窗同頁面尺寸變過就要重新校（`--dry` 會印晒出嚟）。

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
REF = np.asarray(Image.open(os.path.join(HERE, 'ref_turn1.png')).convert('L'), dtype=float).ravel()
REF_NORM = (REF - REF.mean()) / (REF.std() + 1e-6)

# ===================== 可調設定（沿用 gbf-auto 校好嘅數） =====================
CFG = {
    'raid': 'シエテＨＬ',
    'url_marker': 'granbluefantasy',
    'title_markers': ('グランブルー', 'Granblue Fantasy', 'Granblue'),
    # (人數上限, 最低 HP%)；人數越少越可以接受低血線
    'hp_thresholds': ((2, 50), (4, 70), (99, 90)),
    'unknown_screen_limit': 15,
    'captcha_markers': ('access verification', 'enter the verification below',
                        'enter verification here', 'captcha'),
    'full_idle_refresh': 5.0,        # reload 後幾秒冇轉畫面就當發呆／技能停住 -> 再 reload
    'first_full_wait': (3.5, 5.0),   # 入場 boss 動畫 reload 後，第一次撳 FULL 前等 UI 載入
    'turn_ready_sim': 0.95,          # TURN1 入場門檻（改版面／縮放要重新校）
    'turn_changed_sim': 0.85,        # 低過呢個值就當唔係 TURN 畫面
    'page_top': 110,                 # 視窗頂到網頁內容嘅 offset（視窗座標 -> viewport 座標）
    'hp_bar_offset': 8,              # 倒數文字 top - HP 條中心（px）
    'hp_min_y': 0,                   # 掃 HP 條時最低 y（viewport 座標）
    'list_scroll_max': 8,
    'list_scroll_ratio': 0.85,       # 每次向下捲幾多個 container 高度
    'list_refresh': (453, 387),      # list reload button centre
    'preset4': (432, 445),           # 救援検索：設定4（シエテＨＬ）
    'ended_ok': (273, 615),          # ended-raid dialog OK
    'candidate_hp_x': 300,           # 候選卡：HP 條中段嘅 x
    'dialog_limit_ok': (277, 620),   # 揀卡後「参戦人数上限」OK
    'party_confirm': (372, 800),     # 編成畫面：OK
    'party_change_ok': (369, 613),   # パーティ編成変更 confirm OK
    'dialog_max3_ok': (272, 615),    # 「最大3つ」OK
    'max3_rest': (175.0, 200.0),     # 見到「最大3つ」上限提示後休息幾秒先再做
    'dialog_limit_dismiss': (272, 615),  # 一般「参戦人数上限」彈窗
    'victory_ok': (272, 545),        # バトルに勝利 OK
    'exp_ok': (270, 675),            # 獲得経験値 OK
    'mission_close': (267, 712),     # ミッション達成 閉じる
    'treasure_close': (142, 650),    # トレジャーアビリティ 閉じる
    'full_attack': (103, 505),       # バトル：FULL
    'list_wait': 20.0,               # 返列表後等幾秒 confirm 列表頁
    'tab_rebind_wait': 3.0,          # GBF 分頁唔見／連線斷咗之後等幾耐再試
}

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass


class CaptchaDetected(Exception):
    """Access Verification 出現：一定要即刻停 input，交返人手。"""


class TabLost(Exception):
    """GBF 分頁／CDP 連線唔見咗。"""


TAB = None          # cdp.CDP 連線
TARGET_ID = None    # 目前連住嘅 target id
LIST_URL = None     # 返列表要 navigate 去邊
PORT = None
_MOUSE = [300, 300]   # 上次派去頁面嘅 hover 位置（CDP 讀唔到真實 hover，所以自己記）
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
    """連去 GBF 分頁；回傳 (CDP, target_id)。"""
    target = None
    if prefer_id:
        for t in cdp.list_targets(port):
            if t.get('id') == prefer_id:
                target = t
                break
    if target is None or target.get('type') != 'page':
        target = cdp.find_gbf_target(port, CFG['url_marker'], CFG['title_markers'])
    if not target:
        raise TabLost('搵唔到 GBF 分頁（請確認 Chrome 開住 game.granbluefantasy.jp）')
    ws_url = target.get('webSocketDebuggerUrl')
    if not ws_url:
        raise TabLost('target 冇 webSocketDebuggerUrl')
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
    """淨係用喺安全嘅讀取／導航 command（可以重連後重試先好用）。"""
    global TAB
    try:
        return TAB.send(method, params, timeout)
    except (ConnectionError, TimeoutError, OSError):
        log('！CDP 連線斷咗 -> 重連')
        bind(PORT, TARGET_ID)
        return TAB.send(method, params, timeout)


def evaluate(expression, timeout=None):
    try:
        return TAB.evaluate(expression, timeout)
    except (ConnectionError, TimeoutError, OSError):
        log('！CDP 連線斷咗 -> 重連')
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
    """GBF 分頁仲喺度？標題／URL 對唔上就當唔係（例如 CAPTCHA 頁會變英文標題）。"""
    try:
        url = page_url()
        title = page_title()
    except TabLost:
        return False
    if CFG['url_marker'] and CFG['url_marker'] not in url:
        return False
    return any(m in title for m in CFG['title_markers'])


# ===================== 畫面：文字／座標／截圖 =====================
def captcha_present(txt):
    t = (txt or '').lower()
    return any(m in t for m in CFG['captcha_markers'])


def handle_captcha_stop():
    log('！！！ CAPTCHA / Access Verification 出現 -> 立即停止，唔會再送任何輸入。請人手完成驗證，之後自行重新啟動。')
    try:
        screenshot().save(os.path.join(HERE, 'captcha_stop.png'))
        log('captcha screenshot saved: captcha_stop.png')
    except Exception as e:
        log('captcha screenshot failed', repr(e))


def read_text():
    txt = evaluate('document.body ? document.body.innerText : ""')
    txt = txt or ''
    if captcha_present(txt):
        raise CaptchaDetected('Access Verification')
    return txt


LAYOUT_JS = """
(() => {
  const re = /^\\d{2}:\\d{2}:\\d{2}$/;
  const out = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const t = (node.nodeValue || '').trim();
    if (!re.test(t)) continue;
    const el = node.parentElement;
    if (!el) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    out.push([Math.round(r.top), t]);
  }
  return out;
})()
""".strip()


def read_layout():
    """每個倒數時間嘅 viewport-y；HP 條大約喺 countdown top - hp_bar_offset 上面。"""
    rows = evaluate(LAYOUT_JS)
    if not rows:
        return []
    parsed = []
    for row in rows:
        try:
            parsed.append((int(row[0]), str(row[1]).strip()))
        except (TypeError, ValueError, IndexError):
            continue
    parsed.sort()
    return parsed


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
    width = int(info.get('w') or viewport()[0])
    height = int(info.get('h') or viewport()[1])
    result = cdp_call('Page.captureScreenshot', {
        'format': 'png',
        'fromSurface': True,
        'captureBeyondViewport': False,
        'clip': {'x': int(info.get('x') or 0), 'y': int(info.get('y') or 0),
                 'width': width, 'height': height, 'scale': 1},
    }, timeout=20)
    data = result.get('data')
    if not data:
        raise TabLost('Page.captureScreenshot 冇回圖')
    return Image.open(io.BytesIO(base64.b64decode(data))).convert('RGB')


def turn_sim(img):
    """同 gbf-auto 一樣嘅模板比對；y 由「視窗座標」轉做 viewport 座標。"""
    crop = (150, 118 - CFG['page_top'], 235, 150 - CFG['page_top'])
    c = np.asarray(img.crop(crop).convert('L'), dtype=float).ravel()
    a = (c - c.mean()) / (c.std() + 1e-6)
    return float((a * REF_NORM).mean())


# ===================== 輸入（CDP，唔郁實體游標） =====================
def page_xy(x, y):
    """CFG 嘅視窗相對座標 -> viewport 座標。"""
    return x, y - CFG['page_top']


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
    """分幾步 hover 過去（唔會郁你部機嘅游標）。"""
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
    """viewport 座標 click 一下。唔需要 foreground，唔會搶你游標。"""
    if not is_gbf_page():
        log('！而家唔係 GBF 分頁 -> 唔撳')
        return False
    width, height = viewport()
    tx += random.randint(-jit, jit)
    ty += random.randint(-jit, jit)
    tx = min(max(tx, 2), max(2, width - 3))
    ty = min(max(ty, 2), max(2, height - 3))
    mouse_move(tx, ty)
    time.sleep(rnd(0.05, 0.20))
    if not is_gbf_page():
        log('！撳之前分頁已經唔係 GBF -> 唔撳')
        return False
    _dispatch('mousePressed', tx, ty, 1, 'left', 1)
    time.sleep(rnd(0.03, 0.08))
    _dispatch('mouseReleased', tx, ty, 0, 'left', 1)
    time.sleep(rnd(0.02, 0.06))
    return True


def click(x, y, jit=4):
    """CFG 座標（視窗相對）click 一下。"""
    tx, ty = page_xy(x, y)
    return click_viewport(tx, ty, jit)


FIND_TEXT_JS = """
(() => {
  const want = %s;
  const nodes = document.querySelectorAll('a,button,input,div,span,li,p,label');
  let best = null, bestArea = Infinity;
  for (const el of nodes) {
    if ((el.textContent || '').trim() !== want) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 1 || r.height <= 1) continue;
    const area = r.width * r.height;
    if (area < bestArea) { bestArea = area; best = r; }
  }
  if (!best) return null;
  return {x: best.left + best.width / 2, y: best.top + best.height / 2};
})()
""".strip()


def click_text(name):
    """用文字搵按鈕，再用真 CDP click 撳落去（唔用 element.click()，避免 isTrusted=false）。"""
    try:
        rect = evaluate(FIND_TEXT_JS % json.dumps(name))
    except Exception as e:
        log('click_text 搵唔到', name, repr(e))
        return False
    if not rect:
        log('click_text：畫面冇「%s」' % name)
        return False
    return click_viewport(int(round(rect['x'])), int(round(rect['y'])), jit=2)


def reload(tag='reload'):
    """等同 F5（用 CDP，唔需要前景窗）。"""
    cdp_call('Page.reload', {'ignoreCache': False}, timeout=25)
    log(tag, '-> Page.reload')


SCROLL_FIND_JS = """
(() => {
  let best = null, bestScore = 0;
  for (const el of document.querySelectorAll('div,section,main,ul,ol,article')) {
    const score = el.scrollHeight - el.clientHeight;
    if (el.clientHeight < 200 || score <= bestScore) continue;
    const style = getComputedStyle(el);
    if (style.overflowY !== 'auto' && style.overflowY !== 'scroll') continue;
    bestScore = score;
    best = el;
  }
  return best;
})()
""".strip()


def _scroll_js(body_el, body_window):
    """body_el：用 `el` 同 `before` 兩個變數；body_window：搵唔到 container 時嘅 fallback。"""
    return ('(() => { const el = %s;'
            ' if (!el) { const b = window.scrollY; %s '
            'return {ok: false, before: b, after: window.scrollY}; }'
            ' const before = el.scrollTop; %s'
            ' return {ok: true, before: before, after: el.scrollTop,'
            ' max: el.scrollHeight - el.clientHeight}; })()'
            ) % (SCROLL_FIND_JS, body_window, body_el)


def scroll_top():
    try:
        evaluate(_scroll_js('el.scrollTop = 0;', 'window.scrollTo(0, 0);'))
        return True
    except Exception as e:
        log('scroll_top 失敗', repr(e))
        return False


def scroll_down():
    """向下捲一版；回傳 scrollTop 有冇變。"""
    ratio = CFG['list_scroll_ratio']
    try:
        result = evaluate(_scroll_js(
            'el.scrollTop = before + Math.round(el.clientHeight * %s);' % ratio,
            'window.scrollTo(0, b + Math.round(window.innerHeight * %s));' % ratio))
    except Exception as e:
        log('scroll_down 失敗', repr(e))
        return False
    return bool(result) and result.get('before') != result.get('after')


# ===================== 遊戲邏輯（同 gbf-auto 一致） =====================
def is_list_screen(txt):
    return all(s in txt for s in ('救援依頼一覧', '新着マルチ', '救援検索'))


def is_max3_dialog(txt):
    """「救援できるマルチバトルは最大3つまでです。」＝同時受注 3 件嘅上限提示。"""
    t = txt or ''
    return ('最大3つ' in t) or ('最大３つ' in t)


def dismiss_ended_dialog(txt):
    if '終了しているマルチバトル' not in txt:
        return False
    log('ended-raid dialog -> OK, 返去更新列表')
    click(*CFG['ended_ok'])
    time.sleep(rnd(0.4, 0.9))
    return True


def dismiss_max3_dialog(txt):
    """受注上限：撳 OK、休息一輪，再用返列表 URL。回 True 代表已處理。"""
    if not is_max3_dialog(txt):
        return False
    rest = rnd(*CFG['max3_rest'])
    log('max3 dialog -> OK, rest %.0fs' % rest)
    click(*CFG['dialog_max3_ok'])
    time.sleep(rest)
    return_to_list()
    return True


def parse_cards(txt):
    out = []
    for p in txt.split(CFG['raid'])[1:]:
        m = re.search(r'(\d)/6[\s\S]*?(\d{2}:\d{2}:\d{2})[\s\S]*?([^\n\r]+?)からの救援依頼', p)
        if m:
            name = m.group(3).replace('\ufffc', '').strip()
            out.append({'count': int(m.group(1)), 'time': m.group(2), 'name': name})
        else:
            out.append(None)
    return out


def hp_bands(img):
    """回傳所有似 HP 條嘅 (center_y, hp%)，y 係 viewport 座標。"""
    arr = np.asarray(img.convert('RGB'))
    xa = arr[:, 232:352, :].astype(np.int32)
    r, g, b = xa[:, :, 0], xa[:, :, 1], xa[:, :, 2]
    R = (r > 110) & ((r - g) > 30)
    D = (r + g + b) < 260
    rc, dc = R.sum(1), D.sum(1)
    ok = (rc + dc > 60) & (rc > 1) & (rc < 129) & (dc > 5)
    ys = np.where(ok)[0]
    ys = ys[(ys >= CFG['hp_min_y']) & (ys < arr.shape[0])]
    bands, cur = [], []
    for y in ys:
        if cur and y - cur[-1] > 3:
            bands.append(cur)
            cur = []
        cur.append(int(y))
    if cur:
        bands.append(cur)
    bands = [bb for bb in bands if len(bb) >= 3]
    out = []
    for bb in bands:
        pcts = sorted([round(rc[y] / (rc[y] + dc[y]) * 100, 1) for y in bb
                       if rc[y] >= 5 and rc[y] + dc[y] <= 135])
        if not pcts:
            pcts = sorted([round(rc[y] / (rc[y] + dc[y]) * 100, 1) for y in bb])
        out.append(((bb[0] + bb[-1]) // 2, float(pcts[len(pcts) // 2])))
    return out


def build_view(txt, img, layout):
    cards = parse_cards(txt)
    bands = hp_bands(img)
    used = set()
    view = []
    for i, c in enumerate(cards):
        if c is None:
            continue
        match = None
        for j, (top, time_label) in enumerate(layout):
            if j not in used and time_label == c['time']:
                match = (j, top)
                break
        if match is None:
            continue
        used.add(match[0])
        expected = match[1] - CFG['hp_bar_offset']
        best = min(bands, key=lambda b: abs(b[0] - expected), default=None)
        if best is not None and abs(best[0] - expected) <= 14:
            view.append({'i': i, 'count': c['count'], 'time': c['time'], 'name': c['name'],
                         'hp': best[1], 'ym': best[0]})
    return view


def ok_cand(v):
    hp, ym = v.get('hp'), v.get('ym')
    if hp is None or ym is None:
        return False
    n = v['count']
    if n <= 0 or n >= 6:
        return False
    for max_n, min_hp in CFG['hp_thresholds']:
        if n <= max_n:
            return hp >= min_hp
    return hp >= CFG['hp_thresholds'][-1][1]


def is_priority_candidate(v):
    return v['count'] == 1 and v['hp'] is not None and v['hp'] >= 90


def find_candidate_on_list(txt, max_scrolls=None):
    """由頂掃到底：先揀任何 1/6 HP90+；冇就返第一個符合原規則嘅候選。"""
    if max_scrolls is None:
        max_scrolls = CFG['list_scroll_max']
    last_tops = None
    first_normal = None
    first_normal_step = None
    scanned_step = 0
    for step in range(max_scrolls + 1):
        scanned_step = step
        img = screenshot()
        layout = read_layout()
        if not layout:
            read_text()
            log('layout empty -> stop list scan')
            return None
        view = build_view(txt, img, layout)
        log('view' if step == 0 else 'view(scroll%d)' % step, view)
        eligible = [v for v in view if ok_cand(v)]
        priority = next((v for v in eligible if is_priority_candidate(v)), None)
        if priority:
            return priority
        if first_normal is None and eligible:
            first_normal = eligible[0]
            first_normal_step = step
        tops = [top for top, _ in layout]
        if last_tops == tops:
            break
        last_tops = tops
        if step >= max_scrolls:
            break
        if not scroll_down():
            break
        time.sleep(rnd(0.45, 0.7))
    if first_normal is None:
        return None
    if first_normal_step != scanned_step:
        if not scroll_top():
            return None
        time.sleep(rnd(0.2, 0.35))
        for _ in range(first_normal_step):
            if not scroll_down():
                return None
            time.sleep(rnd(0.45, 0.7))
    return first_normal


def return_to_list():
    """返「救援依頼一覧」：navigate 去列表 URL（舊版撳書籤「本」）。"""
    if not LIST_URL:
        log('！冇列表 URL，返唔到列表')
        return False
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
        log('navigate 完都未見到列表 (attempt %d)' % (attempt + 1))
    log('！返列表失敗')
    return False


# ===================== 主流程 =====================
def run(dry=False):
    global LIST_URL
    non_list_streak = 0
    while True:
        try:
            if TAB is None or TAB.closed:
                bind(PORT, TARGET_ID)
            if not is_gbf_page():
                log('！而家唔係 GBF 分頁（標題／URL 唔對）-> 暫停')
                time.sleep(CFG['tab_rebind_wait'])
                bind(PORT, TARGET_ID)
                continue
            if dry:
                txt = read_text()
                layout = read_layout()
                img = screenshot()
                log('title', page_title())
                log('url', page_url())
                log('viewport', viewport())
                log('textlen', len(txt))
                log('layout', layout)
                log('hp_bands', hp_bands(img))
                log('view', build_view(txt, img, layout))
                log('turn_sim', round(turn_sim(img), 3))
                log('is_list_screen', is_list_screen(txt))
                return
            scroll_top()
            time.sleep(rnd(0.1, 0.4))
            txt = read_text()
            if dismiss_ended_dialog(txt):
                continue
            if dismiss_max3_dialog(txt):
                continue
            if not is_list_screen(txt):
                non_list_streak += 1
                log('not list screen; wait', non_list_streak, txt[:40].replace('\n', ' '))
                if non_list_streak >= 3:
                    log('！連續', non_list_streak, '次唔係列表 -> navigate 返列表')
                    return_to_list()
                    non_list_streak = 0
                    continue
                time.sleep(rnd(0.5, 2.0))
                continue
            non_list_streak = 0
            if CFG['raid'] not in txt:
                log('list is not on 設定4 -> click 設定4')
                if not click(*CFG['preset4']):
                    time.sleep(rnd(0.3, 0.8))
                    continue
                time.sleep(rnd(1.0, 2.0))
                txt = read_text()
                if CFG['raid'] not in txt:
                    log('still not シエテＨＬ list -> retry')
                    time.sleep(rnd(0.3, 0.8))
                    continue
            old_txt = txt
            click(*CFG['list_refresh'])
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
            cand = find_candidate_on_list(txt)
            if not cand:
                continue
            log('CANDIDATE', cand)
            # cand['ym'] 係 viewport 座標（HP 條偵測讀嘅係 CDP 截圖），所以用 click_viewport
            if not click_viewport(CFG['candidate_hp_x'], cand['ym']):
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
                    click(*CFG['dialog_limit_ok'])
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
                    click(*CFG['party_change_ok'])
                elif 'サポーター' in txt:
                    click(*CFG['party_confirm'])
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
                log('party flow stuck -> 返列表')
                return_to_list()
                continue
            if dismiss_max3_dialog(txt):
                continue
            if '参戦人数' in txt or '上限' in txt:
                log('limit dialog -> dismiss')
                click(*CFG['dialog_limit_dismiss'])
                time.sleep(rnd(0.3, 1.2))
                continue
            reached = False
            for j in range(40):
                time.sleep(rnd(0.4, 1.0))
                if turn_sim(screenshot()) >= CFG['turn_ready_sim']:
                    reached = True
                    break
            if not reached:
                log('battle screen not reached in 40s -> continue')
                continue
            log('TURN1 screen reached after', j + 1, 's')
            reload('battle reset')
            done = False
            unknown_streak = 0
            for k in range(200):
                sim = -1.0
                for _ in range(20):
                    time.sleep(rnd(0.2, 0.4))
                    sim = turn_sim(screenshot())
                    if sim >= CFG['turn_changed_sim']:
                        break
                log('cycle', k, 'sim', round(sim, 3))
                if sim < CFG['turn_changed_sim']:
                    txt = read_text()
                    if dismiss_ended_dialog(txt):
                        unknown_streak = 0
                        continue
                    if is_max3_dialog(txt):
                        dismiss_max3_dialog(txt)
                        unknown_streak = 0
                        continue
                    if 'バトルに勝利' in txt:
                        log('victory dialog -> OK')
                        click(*CFG['victory_ok'])
                        time.sleep(rnd(2.0, 3.0))
                        unknown_streak = 0
                        continue
                    if '獲得経験値' in txt:
                        log('exp dialog -> OK')
                        click(*CFG['exp_ok'])
                        time.sleep(rnd(2.0, 3.0))
                        unknown_streak = 0
                        continue
                    if 'ミッション達成' in txt:
                        log('mission dialog -> 閉じる')
                        click(*CFG['mission_close'])
                        time.sleep(rnd(2.0, 3.0))
                        unknown_streak = 0
                        continue
                    if ('救援依頼一覧へ' in txt) or ('QUEST RESULT' in txt):
                        log('quest result -> 救援依頼一覧へ')
                        click_text('救援依頼一覧へ')
                        time.sleep(rnd(2.0, 3.0))
                        unknown_streak = 0
                        continue
                    if 'トレジャーアビリティ' in txt:
                        log('treasure dialog -> 閉じる')
                        click(*CFG['treasure_close'])
                        time.sleep(rnd(2.0, 3.0))
                        unknown_streak = 0
                        continue
                    if is_list_screen(txt):
                        log('back on list screen -> restart loop')
                        done = True
                        break
                    if unknown_streak == 0:
                        try:
                            screenshot().save(os.path.join(HERE, 'debug_lowsim.png'))
                        except Exception:
                            pass
                    unknown_streak += 1
                    log('unknown screen text', unknown_streak, txt[:90].replace('\n', ' '))
                    if unknown_streak >= CFG['unknown_screen_limit']:
                        log('！連續', unknown_streak, '次 unknown screen -> 停止，唔再送輸入，請人手處理')
                        return
                    time.sleep(rnd(0.5, 1.5))
                    continue
                unknown_streak = 0
                if sim < CFG['turn_ready_sim']:
                    log('TURN changed -> 返列表')
                    return_to_list()
                    done = True
                    break
                if k == 0:
                    time.sleep(rnd(*CFG['first_full_wait']))
                else:
                    time.sleep(rnd(0.7, 1.8))
                if random.random() < 0.04:
                    d = rnd(0.3, 1.5)
                    log('hesitate %.1fs' % d)
                    time.sleep(d)
                if not click(*CFG['full_attack']):
                    log('FULL 撳唔到 -> 等 %.1fs 後 reload 再試' % CFG['full_idle_refresh'])
                wait_until = time.time() + CFG['full_idle_refresh']
                changed = False
                while time.time() < wait_until:
                    time.sleep(rnd(0.4, 0.7))
                    if turn_sim(screenshot()) < CFG['turn_ready_sim']:
                        changed = True
                        break
                if not changed:
                    log('FULL 後 %.1fs 冇動靜 -> reload 再試' % CFG['full_idle_refresh'])
                    reload('full idle')
            if not done:
                log('turn change not detected -> restart outer loop')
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
                log('重連失敗', repr(e2))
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


def ensure_chrome(args):
    """回傳 debug port。已經有 debug Chrome 就沿用，冇就開一個。"""
    if args.port:
        if not cdp.port_alive(args.port):
            raise SystemExit('port %d 冇 DevTools 回應（Chrome 有冇用 --remote-debugging-port 開？）' % args.port)
        return args.port
    sticky = read_sticky_port()
    if sticky and cdp.port_alive(sticky):
        log('沿用上次嘅 debug Chrome (port %d)' % sticky)
        return sticky
    if args.no_launch:
        raise SystemExit('冇開住嘅 debug Chrome，而 --no-launch 又唔准我開。')
    chrome = args.chrome or cdp.find_chrome()
    if not chrome:
        raise SystemExit('搵唔到 chrome.exe，用 --chrome 指路。')
    profile = args.profile_dir or cdp.default_profile_dir()
    using_default = (os.path.abspath(profile).lower() == os.path.abspath(cdp.default_profile_dir()).lower())
    if using_default and cdp.chrome_running() and not args.force:
        raise SystemExit(
            'Chrome 已經開緊，用緊同一個 profile，新開嘅話 --remote-debugging-port 會被無視。\n'
            '  1) 完全關閉 Chrome 再跑呢個 bat，或\n'
            '  2) 用 --profile-dir 指一個獨立 profile 資料夾（要重新登入 GBF），或\n'
            '  3) 自己開 Chrome 加 --remote-debugging-port=PORT，再用 --port PORT。')
    port = cdp.free_port()
    log('開 Chrome（隨機 debug port %d，profile：%s）' % (port, profile))
    cdp.launch_chrome(port, profile, url=args.url, chrome=chrome)
    if not cdp.wait_debug_port(port, timeout=args.launch_timeout):
        raise SystemExit('等唔到 Chrome DevTools（port %d）' % port)
    write_sticky_port(port)
    return port


def main():
    global PORT, LIST_URL, TARGET_ID
    parser = argparse.ArgumentParser(description='GBF 自動刷本（CDP 版：唔搶滑鼠、唔搶 foreground）')
    parser.add_argument('--port', type=int, help='連去已經開住嘅 debug port（唔開新 Chrome）')
    parser.add_argument('--chrome', help='chrome.exe 路徑')
    parser.add_argument('--profile-dir', help='Chrome user-data-dir（預設用你本機 profile）')
    parser.add_argument('--url', default=cdp.DEFAULT_URL, help='要開嘅遊戲網址')
    parser.add_argument('--list-url', help='「救援依頼一覧」URL（唔指定就自動搵書籤「本」或沿用開機時嗰頁）')
    parser.add_argument('--no-launch', action='store_true', help='唔准自動開 Chrome')
    parser.add_argument('--force', action='store_true', help='就算 Chrome 開緊都用預設 profile 夾硬開多個')
    parser.add_argument('--launch-timeout', type=float, default=45.0)
    parser.add_argument('--dry', action='store_true', help='只讀畫面印狀態（view／turn_sim），唔送任何輸入')
    parser.add_argument('--check', action='store_true', help='只列出 Chrome 分頁然後離開')
    args = parser.parse_args()

    port = ensure_chrome(args)
    PORT = port

    if args.check:
        for t in cdp.list_targets(port):
            print('%-8s %s | %s' % (t.get('type'), (t.get('title') or '')[:40], (t.get('url') or '')[:70]))
        return

    bind(port)
    log('connected target', TARGET_ID, page_title(), page_url())

    if args.list_url:
        LIST_URL = args.list_url
    if not LIST_URL:
        LIST_URL = cdp.find_bookmark_url('本', args.profile_dir or cdp.default_profile_dir())
        if LIST_URL:
            log('列表 URL（書籤「本」）', LIST_URL)
    if not LIST_URL:
        try:
            if is_list_screen(read_text()):
                LIST_URL = page_url()
                log('列表 URL（啟動時嗰頁）', LIST_URL)
        except Exception:
            pass

    try:
        run(dry=args.dry)
    finally:
        if TAB is not None:
            TAB.close()


if __name__ == '__main__':
    main()
