# -*- coding: utf-8 -*-
"""GBF 控制台 —— 設定：預設值、schema、驗證、讀寫 `config.json`。

**這是設定的唯一真相來源**：`gbf_cdp.CFG` 由 `defaults()` 產生，所以命令列版
與 UI 版永遠看到同一組預設值。schema 裡的 `group` / `label` / `help` 就是 UI
設定頁要顯示的東西 —— 以後加新選項只要在這裡補一筆，前端不用改。

原始碼註解裡的說明都搬到 `help` 欄位了（那裡才是使用者真的看得到的地方）。
"""

import json
import os
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(HERE, 'config.json')
FORMAT_VERSION = 1

# ===================== 預設值（與舊版 CFG 逐項相同）=====================
DEFAULTS = {
    'raid_2': '邂逅、黒銀の翼HL',
    'raid_3': '禁望：ナロフィルミダス',
    'raid_4': 'シエテＨＬ',
    'url_marker': 'granbluefantasy',
    'title_markers': ('グランブルー', 'Granblue Fantasy', 'Granblue'),
    'fallback_list_url': 'https://game.granbluefantasy.jp/#quest/assist',

    'card_sel': 'div.btn-multi-raid',
    'gauge_sel': '.prt-raid-gauge',
    'refresh_sel': '.btn-search-refresh',
    'list_scroll_max': 8,
    'list_scroll_ratio': 0.85,
    'hp_thresholds': ((2, 50), (4, 70), (99, 90)),

    'full_attack': (124, 415),
    'full_attack_sel': '.btn-auto',
    'ok_sel': '.btn-usual-ok',
    'close_sel': '.btn-usual-close',
    'party_confirm': (413, 756),
    'party_change_ok': (410, 548),
    'victory_ok': (302, 472),
    'exp_ok': (300, 617),
    'mission_close': (297, 658),
    'treasure_close': (158, 589),
    'turn_crop': (150, 2, 218, 24),
    'turn_ready_sim': 0.95,
    'turn_changed_sim': 0.85,
    'battle_turn_wait': 90.0,
    'unknown_screen_limit': 15,

    'captcha_markers': (
        'access verification', 'enter the verification below', 'enter verification here',
        'players who have continuously accessed the game',
        'required to verify access', '画像認証', '認証文字を入力してください',
        'verify you are human', 'just a moment', 'checking your browser',
        'captcha', 'recaptcha', 'hcaptcha', 'cf-challenge',
        'ロボットではありません', '人機驗證', '驗證碼', '請完成驗證',
    ),
    'list_wait': 20.0,
    'tab_rebind_wait': 3.0,
    'max3_rest': (175.0, 200.0),

    'poll_min': 0.30,
    'poll_max': 0.90,
    'poll_growth': 1.20,
    'text_every': 4,

    'anim_skip_markers': ('ケーニヒ・ベシュテレン',),
    'anim_skip_after': 60.0,
    'anim_skip_max': 3,
    'anim_skip_ready_wait': 20.0,
    'cutin_sels': ('.txt-cutin-party', '.prt-cutin'),

    'max_consecutive_errors': 8,
    'max_consecutive_offpage': 10,
    'max_consecutive_rebind': 3,

    'notify_popup': False,

    'unclaimed_url': 'https://game.granbluefantasy.jp/#quest/assist/unclaimed',
    'unclaimed_every': 2,
    'unclaimed_max': 20,
}

# ===================== schema =====================
# (key, group, label, help, type, {min,max,step,unit,advanced})
# advanced=True 的收進 UI 的「進階／校準」折疊區（平常不需要動）。
_S = [
    # ---- 目標 ----
    ('raid_2', '目標', '救援設定 2 Raid 名稱', '救援設定 2 要打的卡片名稱（包含這個文字即可）；救援設定 1 不看名稱。', 'str', {}),
    ('raid_3', '目標', '救援設定 3 Raid 名稱', '救援設定 3 要打的卡片名稱（包含這個文字即可）；救援設定 1 不看名稱。', 'str', {}),
    ('raid_4', '目標', '救援設定 4 Raid 名稱', '救援設定 4 要打的卡片名稱（包含這個文字即可）；救援設定 1 不看名稱。', 'str', {}),
    ('url_marker', '目標', '網址特徵', 'GBF 分頁的網址必須包含這個字串。', 'str', {'advanced': True}),
    ('title_markers', '目標', '標題特徵', '標題包含其中任一個字串才算 GBF 分頁（CAPTCHA 頁標題會變成英文，藉此分辨）。', 'str_list', {'advanced': True}),
    ('fallback_list_url', '目標', '後備列表網址',
     '找不到書籤「本」、啟動時也不在列表頁時，用這個網址回列表（留空＝不自動回列表）。'
     '全新下載、第一次使用的人就是靠這一項才不會原地空轉。', 'str', {}),

    # ---- 救援一覧 ----
    ('hp_thresholds', '救援一覧', 'HP 門檻', '救援設定 2、3、4 用：每列是「人數上限 → 最低 HP%」，以 6 人 raid 為基準；遇到 18／30 人 raid 會按容量比例換算（例 30 人時上限 2、4 相當於 10、20 人）。人數 ≤ 換算後上限時 HP 要高於第二欄才會被選。', 'pairs_int', {}),
    ('list_scroll_max', '救援一覧', '最多捲動次數', '救援設定 2、3、4 找不到候選時，列表最多往下捲幾次。', 'int', {'min': 0, 'max': 50}),
    ('list_scroll_ratio', '救援一覧', '每次捲動比例', '一次捲動幾頁（0.85 = 85% 的可視高度）。', 'float', {'min': 0.1, 'max': 1.0, 'step': 0.05, 'advanced': True}),
    ('card_sel', '救援一覧', '卡片 selector', '救援卡片的 CSS selector（遊戲改版時要重新校準）。', 'str', {'advanced': True}),
    ('gauge_sel', '救援一覧', 'HP 條 selector', '卡片裡 HP 條的 selector，讀 style 的 width 百分比。', 'str', {'advanced': True}),
    ('refresh_sel', '救援一覧', '更新按鈕 selector', '列表「更新」按鈕的 selector。', 'str', {'advanced': True}),

    # ---- 戰鬥畫面 ----
    ('full_attack_sel', '戰鬥畫面', 'FULL 按鈕 selector', '戰鬥畫面的 FULL（自動攻擊）按鈕；找不到才用下面的座標。', 'str', {}),
    ('full_attack', '戰鬥畫面', 'FULL 座標', 'FULL 按鈕的 viewport CSS 座標（備援）。', 'point', {'advanced': True}),
    ('battle_turn_wait', '戰鬥畫面', '等回合轉換上限', '點 FULL 之後最多等幾秒；full-auto 出招實測約 15 秒。', 'float', {'min': 10.0, 'max': 300.0, 'step': 5.0, 'unit': '秒'}),
    ('ok_sel', '戰鬥畫面', 'OK selector', 'GBF 標準 OK 按鈕。', 'str', {'advanced': True}),
    ('close_sel', '戰鬥畫面', '閉じる selector', 'GBF 標準「閉じる」按鈕。', 'str', {'advanced': True}),
    ('party_confirm', '戰鬥畫面', 'サポーター OK 座標', 'サポーター畫面的 OK 座標。', 'point', {'advanced': True}),
    ('party_change_ok', '戰鬥畫面', '編成變更 OK 座標', '「パーティ編成変更」確認 OK 的座標。', 'point', {'advanced': True}),
    ('victory_ok', '戰鬥畫面', '勝利 OK 座標', '「バトルに勝利」OK 的座標。', 'point', {'advanced': True}),
    ('exp_ok', '戰鬥畫面', '經驗值 OK 座標', '「獲得経験値」OK 的座標。', 'point', {'advanced': True}),
    ('mission_close', '戰鬥畫面', '任務達成 閉じる 座標', '「ミッション達成」閉じる 的座標。', 'point', {'advanced': True}),
    ('treasure_close', '戰鬥畫面', 'トレジャー 閉じる 座標', '「トレジャーアビリティ」閉じる 的座標。', 'point', {'advanced': True}),
    ('turn_crop', '戰鬥畫面', 'TURN 模板位置', 'TURN 標籤的裁切框（x, y, 寬, 高），只給 --dry 的模板比對用。', 'rect', {'advanced': True}),
    ('turn_ready_sim', '戰鬥畫面', 'TURN 相符門檻', '模板比對的相似度門檻（後備用）。', 'float', {'min': 0.0, 'max': 1.0, 'step': 0.01, 'advanced': True}),
    ('turn_changed_sim', '戰鬥畫面', 'TURN 變化門檻', '模板比對判斷回合變化的門檻（後備用）。', 'float', {'min': 0.0, 'max': 1.0, 'step': 0.01, 'advanced': True}),
    ('unknown_screen_limit', '戰鬥畫面', '未知畫面上限', '連續幾次看不懂畫面就放棄（後備計數）。', 'int', {'min': 1, 'max': 100, 'advanced': True}),

    # ---- 節奏與輪詢 ----
    ('poll_min', '節奏與輪詢', '輪詢最短間隔', '戰鬥等待時第一次查詢的間隔（秒）。', 'float', {'min': 0.05, 'max': 5.0, 'step': 0.05, 'unit': '秒'}),
    ('poll_max', '節奏與輪詢', '輪詢最長間隔', '沒變化就一直退避，最多退到這個間隔（秒）。', 'float', {'min': 0.1, 'max': 10.0, 'step': 0.1, 'unit': '秒'}),
    ('poll_growth', '節奏與輪詢', '輪詢退避倍率', '每次沒變化就把間隔乘上這個倍率。', 'float', {'min': 1.0, 'max': 3.0, 'step': 0.05}),
    ('text_every', '節奏與輪詢', '整頁文字讀取頻率', '每幾輪才讀一次整頁 innerText（那個很貴）；畫面跳出東西時一律會讀。', 'int', {'min': 1, 'max': 50}),
    ('list_wait', '節奏與輪詢', '等列表出現上限', '導覽回列表後，最多等幾秒確認列表真的出現了。', 'float', {'min': 5.0, 'max': 120.0, 'step': 5.0, 'unit': '秒'}),
    ('tab_rebind_wait', '節奏與輪詢', '重連間隔', '分頁／CDP 有問題時，隔幾秒重試一次。', 'float', {'min': 1.0, 'max': 30.0, 'step': 1.0, 'unit': '秒'}),
    ('max3_rest', '節奏與輪詢', '最大3つ休息', '出現「救援できるマルチバトルは最大3つまでです。」之後隨機休息幾秒（範圍）。', 'range', {'min': 0.0, 'max': 3600.0, 'step': 5.0, 'unit': '秒'}),

    # ---- 長動畫跳過 ----
    ('anim_skip_markers', '長動畫跳過', '動畫標記字串', '畫面出現這些字樣就 reload 跳過長動畫（換隊伍時改這裡）。', 'str_list', {}),
    ('anim_skip_after', '長動畫跳過', '備援跳過秒數', '等超過這麼久還沒轉回合也 reload 一次。', 'float', {'min': 10.0, 'max': 300.0, 'step': 5.0, 'unit': '秒'}),
    ('anim_skip_max', '長動畫跳過', '每場跳過上限', '一場最多 reload 幾次，避免無限迴圈。', 'int', {'min': 0, 'max': 20}),
    ('anim_skip_ready_wait', '長動畫跳過', '補按 FULL 等待上限', 'reload 後等 FULL 按鈕出現的上限，等到要補按一次。', 'float', {'min': 5.0, 'max': 120.0, 'step': 1.0, 'unit': '秒'}),
    ('cutin_sels', '長動畫跳過', 'cut-in selector', '招式 cut-in 的容器；每一輪都會讀它的 textContent（單一小元素，很便宜）。', 'str_list', {'advanced': True}),

    # ---- 未確認バトル ----
    ('unclaimed_every', '未確認バトル', '每幾場清一次', '每打這麼多場就清一次未確認バトル（累積 5 件就不能參加 raid）。', 'int', {'min': 0, 'max': 50}),
    ('unclaimed_max', '未確認バトル', '一次最多清幾件', '一次清理的上限，避免卡在同一個畫面。', 'int', {'min': 1, 'max': 200}),
    ('unclaimed_url', '未確認バトル', '未確認バトル網址', '未確認バトル列表的網址。', 'str', {'advanced': True}),

    # ---- 安全與通知 ----
    ('max_consecutive_errors', '安全與通知', '例外連續上限', '連續幾次未預期例外就安全停止（不要無限重試）。', 'int', {'min': 1, 'max': 100}),
    ('max_consecutive_offpage', '安全與通知', '非 GBF 分頁上限', '連續幾次發現不是 GBF 分頁就安全停止（可能被登出）。', 'int', {'min': 1, 'max': 200}),
    ('max_consecutive_rebind', '安全與通知', '重連失敗上限', 'CDP 連續重連失敗幾次就安全停止。', 'int', {'min': 1, 'max': 50}),
    ('captcha_markers', '安全與通知', '驗證頁文字', '整頁文字出現這些字串就當成驗證／反機器人頁面，立即停止所有輸入。', 'str_list', {'advanced': True}),
    ('notify_popup', '安全與通知', '停止時跳 MessageBox', '安全停止時除了音效之外，額外跳一個 Windows 訊息框。', 'bool', {}),
]

# 複合型別 -> 套用時要轉成的 Python 形狀（保持與舊版 CFG 完全一致）
_COMPOSITE = {
    'str_list': tuple,
    'point': tuple,
    'rect': tuple,
    'range': tuple,
    'pairs_int': lambda v: tuple(tuple(x) for x in v),
}

_TYPE_LABELS = {
    'str': '文字', 'int': '整數', 'float': '小數', 'bool': '開關',
    'str_list': '字串清單', 'point': '座標 (x, y)', 'rect': '矩形 (x, y, 寬, 高)',
    'range': '範圍 (最小, 最大)', 'pairs_int': '整數配對列表',
}

SCHEMA = [
    {
        'key': key, 'group': group, 'label': label, 'help': help, 'type': typ,
        'default': None,   # 稍後填
        'min': opt.get('min'), 'max': opt.get('max'), 'step': opt.get('step'),
        'unit': opt.get('unit'), 'advanced': bool(opt.get('advanced')),
        'type_label': _TYPE_LABELS.get(typ, typ),
    }
    for key, group, label, help, typ, opt in _S
]
_BY_KEY = {item['key']: item for item in SCHEMA}


def _jsonable(value):
    """tuple -> list，讓 schema 的 default 可以直接塞進 JSON。"""
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


for _item in SCHEMA:
    _item['default'] = _jsonable(DEFAULTS.get(_item['key']))


def groups():
    """回傳 [(group, [schema...]), ...]，保持 schema 裡第一次出現的順序。"""
    out = []
    for item in SCHEMA:
        for pair in out:
            if pair[0] == item['group']:
                pair[1].append(item)
                break
        else:
            out.append((item['group'], [item]))
    return out


def defaults():
    """回傳一份新的 CFG 字典（複合型別保持 tuple，與舊版行為一致）。"""
    return dict(DEFAULTS)


def config_path():
    return os.environ.get('GBF_CONFIG') or DEFAULT_PATH


# ===================== 驗證 =====================
def _bad(key, message):
    return (key, message)


def _num(value, item, cast):
    try:
        out = cast(value)
    except (TypeError, ValueError):
        return None, _bad(item['key'], '必須是數字')
    if isinstance(value, bool):
        return None, _bad(item['key'], '必須是數字（不是開關）')
    if cast is int and float(value) != out:
        return None, _bad(item['key'], '必須是整數')
    low, high = item.get('min'), item.get('max')
    if low is not None and out < low:
        return None, _bad(item['key'], '必須 ≥ %s' % low)
    if high is not None and out > high:
        return None, _bad(item['key'], '必須 ≤ %s' % high)
    return out, None


def _seq(value, item, cast, length):
    if not isinstance(value, (list, tuple)):
        return None, _bad(item['key'], '必須是 %d 個數字的序列' % length)
    if len(value) != length:
        return None, _bad(item['key'], '必須剛好 %d 個數字' % length)
    out = []
    for v in value:
        n, err = _num(v, {**item, 'min': None, 'max': None}, cast)
        if err:
            return None, err
        out.append(n)
    return out, None


def coerce(key, value):
    """驗證單一欄位。回傳 (值, 錯誤訊息)。"""
    item = _BY_KEY.get(key)
    if item is None:
        return None, '未知的設定項目：%s' % key
    typ = item['type']

    if typ == 'str':
        if not isinstance(value, str):
            return None, '必須是文字'
        return value, None

    if typ == 'bool':
        if not isinstance(value, bool):
            return None, '必須是 true／false'
        return value, None

    if typ == 'int':
        return _num(value, item, int)

    if typ == 'float':
        return _num(value, item, float)

    if typ == 'str_list':
        if isinstance(value, str):
            value = [line.strip() for line in value.splitlines() if line.strip()]
        if not isinstance(value, (list, tuple)):
            return None, '必須是字串列表'
        out = []
        for v in value:
            if not isinstance(v, str) or not v.strip():
                return None, '清單裡有空字串或非文字項目'
            out.append(v)
        return out, None

    if typ in ('point', 'rect', 'range'):
        # 座標與矩形是像素，保持整數（PIL 的 crop 與 CDP 座標都吃整數最保險）
        length = 2 if typ in ('point', 'range') else 4
        cast = float if typ == 'range' else int
        out, err = _seq(value, item, cast, length)
        if err:
            return None, err[1]
        if typ == 'range' and out[0] > out[1]:
            return None, '下限不可以大於上限'
        return out, None

    if typ == 'pairs_int':
        if not isinstance(value, (list, tuple)) or not value:
            return None, '至少要有一列'
        out = []
        for row in value:
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                return None, '每一列必須是兩個整數（人數上限, 最低 HP%）'
            nums = []
            for v in row:
                n, err = _num(v, {**item, 'min': None, 'max': None}, int)
                if err:
                    return None, err[1]
                nums.append(n)
            out.append(nums)
        return out, None

    return None, '不支援的型別：%s' % typ


def validate(values, base=None):
    """驗證一批欄位並與 base（現值或預設）合併。

    回傳 (merged_raw, errors)；errors 是 {key: 訊息}。merged_raw 是
    **複合型別已轉成 tuple／清單已轉成 list** 的 JSON 友善形狀。
    """
    base = dict(base if base is not None else DEFAULTS)
    merged = {k: _jsonable(v) for k, v in base.items()}
    errors = {}
    for key, value in (values or {}).items():
        out, err = coerce(key, value)
        if err:
            errors[key] = err
        else:
            merged[key] = _jsonable(out)
    return merged, errors


def to_cfg(raw):
    """把（JSON 形狀的）設定轉成 gbf_cdp 要的 Python 形狀。"""
    cfg = dict(DEFAULTS)
    cfg.update(raw or {})
    for key, value in list(cfg.items()):
        item = _BY_KEY.get(key)
        if item is None:
            continue
        caster = _COMPOSITE.get(item['type'])
        if caster is not None:
            cfg[key] = caster(value)
    cfg['title_markers'] = tuple(cfg.get('title_markers') or ())
    return cfg


def diff_from_default(values):
    """回傳與預設不同的欄位（UI 顯示「已改動」用）。"""
    out = {}
    for key, value in (values or {}).items():
        if _jsonable(DEFAULTS.get(key)) != _jsonable(value):
            out[key] = value
    return out


# ===================== 讀寫 =====================
def load(path=None):
    """讀 config.json。回傳 (values, warnings)；檔案不存在不算錯誤。"""
    path = path or config_path()
    warnings = []
    if not path or not os.path.exists(path):
        return {}, warnings
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        return {}, ['讀不到 %s：%r（已改用預設值）' % (path, e)]
    if not isinstance(data, dict):
        return {}, ['%s 的內容不是物件（已改用預設值）' % path]
    values = data.get('values') if isinstance(data.get('values'), dict) else data
    clean, errors = validate(values)
    for key, message in sorted(errors.items()):
        warnings.append('%s：%s（已改用預設值）' % (key, message))
    # 只留下真的有被寫入的欄位，避免把預設值全部當成「使用者設定」
    stored = {k: v for k, v in clean.items() if k in (values or {})}
    return stored, warnings


def save(values, path=None):
    """寫入 config.json（只有與預設不同的欄位才存，方便手動編輯）。"""
    path = path or config_path()
    merged, errors = validate(values)
    if errors:
        raise ValueError('設定驗證失敗：%s' % json.dumps(errors, ensure_ascii=False))
    keep = diff_from_default(merged)
    payload = {
        'version': FORMAT_VERSION,
        'note': 'GBF 控制台設定；只有與預設不同的欄位會被寫在這裡。刪掉這個檔案就回到預設值。',
        'values': keep,
    }
    parent = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + '.', suffix='.tmp', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return keep
