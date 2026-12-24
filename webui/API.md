# GBF 控制台 —— 本機 Web UI API 契約

這份文件是**前後端的唯一契約**：`gbf_webui.py`（後端）與 `webui/`（前端）都必須照著它實作。

- 只用 Python 標準庫（`http.server` + `json` + `secrets`），**不新增任何 pip 套件**。
- 只綁 `127.0.0.1`，不對外網開放。
- 前端**不得使用任何 CDN／外部資源**（要能在完全離線的機器上開起來），vanilla JS，無框架、無 build step。
- 介面文字一律**繁體中文（書面語）**，與 README 一致。程式碼註解也用繁體中文。

---

## 0. 存取控制（token）

伺服器啟動時產生一組隨機 token，並印出完整網址：

```
http://127.0.0.1:8760/?t=<token>
```

規則：

| 路徑 | 是否需要 token |
|---|---|
| `GET /`（index.html） | **不用**（沒有 token 時頁面顯示提示） |
| `GET /static/*`（→ `webui/` 目錄） | 不用 |
| `GET /favicon.ico` | 不用 |
| 其他所有 `/api/*` | **要** |

`GET /static/<檔名>` 直接對應 `webui/<檔名>`（只允許白名單副檔名：`.html` `.js` `.css`
`.svg` `.png` `.ico` `.json` `.txt` `.woff2` `.map`；不接受任何 `/` 或 `..`，所以不會
有路徑穿越）。頁面刻意用 `/static/app.js` 而不是相對路徑 —— 相對路徑會變成
`/app.js`，那不在免 token 的清單裡。

token 可用兩種方式帶：

1. query string：`?t=<token>`（SSE 的 `EventSource` 只能這樣帶）
2. 請求標頭：`X-GBF-Token: <token>`（`fetch` 一律用這個；前端把 token 記在 `sessionStorage`）

驗證失敗：`401` + `{"ok": false, "error": "bad token"}`。

其他防護（後端負責，前端不用管）：

- `Host` 標頭必須是 `127.0.0.1:<port>` 或 `localhost:<port>`（防 DNS rebinding）
- POST 必須帶 `Origin`，且必須是本機控制台的同源網址
- POST 必須帶單一合法 `Content-Length`；不接受 `Transfer-Encoding`，body 上限為 1 MB
- 所有回應都帶 `Cache-Control: no-store`

---

## 1. 通用格式

- 回應一律 `Content-Type: application/json; charset=utf-8`，物件最外層一定有 `ok` 布林值。
- 失敗：`{"ok": false, "error": "<人類可讀訊息>"}`，HTTP 狀態碼 4xx/5xx。
- 時間：秒級 Unix timestamp（float）與 `HH:MM:SS` 字串並存，前端自己挑要顯示哪個。

---

## 2. `GET /api/state`

回傳完整狀態快照。**這是前端唯一需要的狀態來源**（SSE 只是把它推過來）。

```jsonc
{
  "ok": true,
  "now": 1735031234.56,
  "server": {
    "version": "1.0",
    "started_at": 1735030000.0,
    "url": "http://127.0.0.1:8760/",     // 不含 token 的顯示用網址
    "uptime": 1234.5
  },

  // ---- 這次執行（session）----
  "session": {
    "running": true,          // 背景執行緒還活著
    "paused": false,
    "phase": "battle",        // 機器可讀，見下表
    "phase_label": "戰鬥中",   // 直接顯示用
    "phase_since": 1735031200.0,
    "started_at": 1735031000.0,
    "finished_at": null,
    "stop_requested": false,  // 已請求停止（還在收尾）
    "stop_mode": null,        // null | "safe" | "now"
    "reason": null            // 上一次結束的原因（字串）
  },

  // ---- 執行選項（本次啟動帶的參數，唯讀）----
  "options": {
    "assist_preset": 1, "dry": false, "max_battles": 0, "no_cleanup": false,
    "skip_cutin": true, "port": null, "keep_chrome": false, "notify": false,
    "one_cycle": false, "one_cycle_loop": false, "one_cycle_url": null
  },

  // ---- 數字統計 ----
  "stats": {
    "battles_done": 3,
    "max_battles": 0,             // 0 = 不限
    "turn": "2",                  // 目前回合（字串或 null）
    "candidate": {                // 目前選中的卡片，或 null
      "i": 4, "count": 3, "hp": 82.0, "time": "12:34", "request": "シエテ"
    },
    "cards_seen": 14,             // 本場掃描過幾張卡
    "polls_last": 48,             // 上一場輪詢次數（＝每場 CDP 呼叫量的指標）
    "text_reads_last": 12,        // 上一場 innerText 次數
    "anim_skips_last": 1,         // 上一場長動畫跳過次數
    "rest_remaining": null,       // 休息倒數秒數（float）或 null
    "rest_total": null,           // 這次休息總長（float）或 null
    "rest_until": null,           // 休息結束的 timestamp 或 null
    "no_candidate_streak": 0,     // 連續幾輪找不到可打的候選（卡住時看這個）
    "last_error": null,           // {time, text} 或 null
    "last_action": null,          // {t, a, ...} 或 null（來自 note()）
    "trail": [],                  // 最近 20 筆動作（note() 的內容）
    "error_streak": 0,
    "offpage_streak": 0
  },

  // ---- 上一次安全停止的案發現場 ----
  "stop": null,      // 或見下方「stop 的形狀」

  // ---- Chrome／CDP ----
  "chrome": {
    "port": 51234,
    "profile": "C:\\\\...\\\\chrome-profile",
    "connected": true,
    "url": "https://game.granbluefantasy.jp/#quest/assist",
    "title": "グランブルーファンタジー"
  },

  // ---- 日誌 ----
  "log": {
    "seq": 812,                  // 目前最新一筆的序號（用於 since）
    "count": 812,                // ring buffer 內筆數
    "file": "C:\\\\...\\\\gbf_cdp.log",
    "file_size": 212345,
    "file_lines": 3456
  },

  // ---- 設定 ----
  "config": {
    "rev": 3,                    // 設定版本，改一次 +1
    "dirty": false               // 是否與 config.json 不同
  }
}
```

### `stop` 的形狀（非 null 時）

由 `gbf_cdp.stop_and_capture()` 產生（同時也會寫成 `stop_<kind>.json`）：

```jsonc
{
  "time": "2026-12-24 17:43:31",
  "kind": "captcha",        // captcha | error | offpage | disconnect | user | stop
  "reason": "偵測到 CAPTCHA／Access Verification：iframe=…",
  "url": "https://game.granbluefantasy.jp/#quest/assist",
  "title": "グランブルーファンタジー",
  "viewport": [646, 972],
  "battles_done": 3,
  "cooldown": {"max3_rest": [175.0, 200.0], "list_wait": 20.0, "battle_turn_wait": 90.0},
  "screenshot": "captcha_stop.png",   // 可能為 null（使用者自己按停止時不留截圖）
  "json": "captcha_stop.json",
  "recent_actions": [{"t": "17:43:20", "a": "click", "what": "sel:.btn-auto", "x": 124, "y": 415}]
}
```

### `session.phase` 一覽

| phase | phase_label |
|---|---|
| `idle` | 閒置 |
| `starting` | 啟動中 |
| `chrome` | 開啟／連線 Chrome |
| `cleanup` | 開場清理未確認バトル |
| `list` | 救援依頼一覧 |
| `refresh` | 更新列表 |
| `pick` | 挑選候選卡 |
| `party` | 編成／サポーター |
| `battle` | 戰鬥中 |
| `wait_ready` | 等戰鬥可出招 |
| `result` | 結算 |
| `unclaimed` | 清理未確認バトル |
| `rest` | 休息中 |
| `paused` | 已暫停 |
| `needs_login` | 需要手動登入 |
| `stopping` | 停止中 |
| `stopped` | 已停止 |
| `error` | 異常結束 |

（前端請對未知 phase 做 fallback：直接顯示字串，不要爆掉。）

---

## 3. `GET /api/events`（SSE）

`text/event-stream`。前端用 `new EventSource('/api/events?t=' + token + '&since=' + seq)`。

送的 event：

```
event: state
data: { …與 GET /api/state 完全相同的物件… }

event: log
data: {"seq":813,"ts":"17:43:31","level":"info","text":"點擊 FULL (TURN 1)"}

event: ping
data: {"now":1735031234.56}
```

規則：

- 連上後**先送一次 `state`**（讓前端立刻有東西顯示）。
- 之後 `state` 至少每 1 秒送一次；狀態有變（phase／統計數字）可提前送。
- `log` 事件即時推送（來源是後端的 ring buffer）。
- 每 15 秒送一次 `ping`，並在閒置時送 `: keepalive` 註解行，避免中間的 proxy／防火牆斷線。
- 前端斷線時 `EventSource` 會自動重連；重連後要帶 `since=<最後收到的 seq>`，後端會把漏掉的 `log` 事件補送（`state` 本來就每次重送）。
- 後端每個連線用獨立執行緒；**連線數上限 16**，超過回 `503`
  （`{"ok": false, "error": "同時連線的即時串流太多（上限 16），請稍後再試"}`），
  前端把 503 當成一般的「連線中斷，重連中」處理即可（`EventSource` 自己會退避重試）。
- ring buffer 滿了（預設 2000 筆）會從最舊的開始丟：**SSE 不會補送已經被丟掉的行**，
  所以前端可能看到 `seq` 跳號。要判斷「有東西被丟掉」請看 `GET /api/log` 的
  `"reset": true`／`"truncated": true`（前端收到 `reset` 時應清空重畫）。

---

## 4. 日誌

### `GET /api/log?since=<seq>&limit=<n>&q=<text>&level=<info|warn|error>`

從 ring buffer 取日誌（`since` 為**不含**，回傳 `seq > since` 的）。

```jsonc
{
  "ok": true,
  "entries": [
    {"seq": 812, "ts": "17:43:31", "date": "2026-12-24", "level": "info", "text": "點擊 FULL (TURN 1)"}
  ],
  "next": 812,          // 前端下次要帶的 since
  "reset": false,       // true = 舊資料已被 ring buffer 丟掉，前端應清空重畫
  "levels": {"info": 800, "warn": 10, "error": 2},
  "buffer_size": 2000
}
```

- `q`：不分大小寫的子字串搜尋（後端過濾）。
- `level`：只看某個級別（`warn` 表示 `warn` + `error`）。
- 一次最多回 `limit`（預設 500，上限 2000）筆。

### `GET /api/log/file?tail=<n>&q=<text>&level=<...>`

讀**整個 `gbf_cdp.log` 檔**的最後 `n` 行（預設 2000，上限 20000），語意同上，
另帶 `"total_lines": 12345` 與 `"truncated": true|false`。

### `GET /api/log/download`

回傳 `gbf_cdp.log`，`Content-Disposition: attachment; filename="gbf_cdp.log"`，
`Content-Type: text/plain; charset=utf-8`。

---

## 5. 設定

### `GET /api/config`

```jsonc
{
  "ok": true,
  "path": "C:\\\\...\\\\config.json",
  "exists": true,
  "rev": 3,
  "values": { "raid_2": "邂逅、黒銀の翼HL", "raid_3": "禁望：ナロフィルミダス",
              "raid_4": "シエテＨＬ", "max3_rest": [175.0, 200.0], … },
  "defaults": { … },
  "schema": [
    {
      "key": "raid_2",
      "group": "目標",
      "label": "救援設定 2 Raid 名稱",
      "help": "救援設定 2 要打的卡片名稱（包含這個文字即可）；救援設定 1 不看名稱。",
      "type": "str",              // str|int|float|bool|str_list|point|rect|range|pairs_int
      "default": "邂逅、黒銀の翼HL",
      "min": null, "max": null,   // int/float 用
      "step": null,               // int/float 用
      "unit": null,               // 顯示用（例如 "秒"、"%"）
      "advanced": false           // true = 收在「進階」折疊區
    }
  ]
}
```

`type` 的資料形狀：

| type | JSON 形狀 | 前端控件 |
|---|---|---|
| `str` | `"abc"` | 單行文字 |
| `int` / `float` | `3` / `0.3` | 數字輸入 |
| `bool` | `true` | 核取方塊 |
| `str_list` | `["a","b"]` | 一行一個字串的 textarea（或逗號分隔可切換） |
| `point` | `[x, y]` | 兩個數字輸入 |
| `rect` | `[x, y, w, h]` | 四個數字輸入 |
| `range` | `[min, max]` | 兩個數字輸入（例如休息秒數） |
| `pairs_int` | `[[max_n, min_hp], …]` | 可增刪的列（例如 HP 門檻） |

`schema` 依 `group` 排序，前端照 `group` 分組、組內照陣列順序。`advanced: true` 的
收在折疊區。

### `POST /api/config`

```jsonc
// 請求
{"values": {"raid_2": "邂逅、黒銀の翼HL", "raid_3": "禁望：ナロフィルミダス",
            "raid_4": "シエテＨＬ", "hp_thresholds": [[2, 50], [4, 70], [99, 90]], …}}
// 回應
{"ok": true, "rev": 4, "applied": "live", "warnings": ["battle_turn_wait 調低可能會誤判逾時"]}
```

- 只送有變的欄位也可以（後端與現值合併）。
- 型別／範圍錯誤 → `400` 並回 `{"ok": false, "error": "...", "fields": {"battle_turn_wait": "必須 >= 5"}}`。
- 成功會**寫入 `config.json`** 並即時套用到執行中的 session（多數設定下一輪迴圈生效）。

### `POST /api/config/reset`

`{"keys": ["raid_2"]}` 或 `{"all": true}` → 還原預設值。

---

## 6. 執行控制

### `POST /api/start`

```jsonc
{
  "assist_preset": 1,    // 救援設定 1／2／3／4；1 = 不看名稱、HP、人數，直接進更新後第一張
  "dry": false,          // 只讀畫面、不送輸入
  "max_battles": 0,      // 0 = 不限
  "no_cleanup": false,   // 開場不清未確認バトル
  "skip_cutin": true,    // 長動畫跳過
  "port": null,          // 指定 debug port（null = 自動／沿用 .debug_port）
  "profile_dir": null,   // null = ./chrome-profile
  "chrome": null,        // chrome.exe 路徑
  "url": null,           // 啟動時要開的遊戲網址
  "list_url": null,      // 「救援依頼一覧」URL
  "no_launch": false,    // 不准自動開 Chrome
  "keep_chrome": false,  // 結束時保留 debug Chrome
  "notify": false        // 安全停止時額外跳 MessageBox
}
```

回應：`{"ok": true, "started_at": 1735031000.0}`。
已經在跑 → `409` + `{"ok": false, "error": "已經在執行中"}`。

後端行為：把這些參數交給背景執行緒執行 `gbf_cdp.run_session(...)`；
執行緒結束後狀態留在 `stopped`／`error`，並保留最後的 `reason`。
`assist_preset` 只接受整數 1、2、3、4（其他值會正規化回 1）。設定 1 是完整快速路徑；
設定 2、3、4 沿用原本的 Raid 名稱、HP／人數門檻與掃描流程。

### `POST /api/one_cycle`

一鍵執行單次或循環流程：開目標網址（預設 `#quest/supporter/104061/3`）→ 確認サポーター OK →
FULL AUTO 到 TURN ≥ 2 → 右上 menu → 撤退 → 確認撤退完成 → 按一次撤退完成畫面的 Next
（`.prt-command-end.retire .btn-result`）→ 到結果畫面。body 可省略或傳 `loop`：

```json
{
  "loop": false,   // false（預設）= 只做一輪；true = 每輪完成後自動重跑，直到停止或中止
  "url": null      // null／省略 = 預設網址；或填 https://game.granbluefantasy.jp/#quest/supporter/<關卡ID>/<難度>
}
```

回應：`{"ok": true, "loop": false, "url": "https://game.granbluefantasy.jp/#quest/supporter/104061/3", "started_at": 1735031000.0}`。
已在執行中 → `409` + `{"ok": false, "error": "已經在執行中"}`。
網址不是允許的 GBF https 官網 supporter 格式 → `400`，不會啟動 session。

這個端點固定使用 `one_cycle=true`、`no_cleanup=true`、`dry=false`，並把 `loop` 原樣
記到 `one_cycle_loop`、把驗證後（去尾斜線、只留指定 fragment）的網址記到 `one_cycle_url`；
不沿用一般 `/api/start` 的控制頁選項，與正常刷本共用同一個執行鎖。循環模式在每輪按完
Next 到結果畫面後，直接回目標 supporter 網址重開下一輪（進場未觸發才開結果連結重試）；
`stop` 的 `safe` 會做完目前這一輪（含 Next）才停，`now` 會立刻中止。サポーター OK
的 selector 會用網址裡的 quest id／type id 推導；任何一步畫面不確定就中止整個流程並回報
原因，不會盲目按 OK。詳細流程見 README「單次／循環流程」。

### `POST /api/stop`

```jsonc
{"mode": "safe"}   // "safe"（預設）：等這一輪做完再收尾
                   // "now"：立刻中斷目前的等待（緊急用），仍會走完整 shutdown
```

回應：`{"ok": true, "mode": "safe"}`。沒有在跑 → `409`。

### `POST /api/pause`

```jsonc
{"paused": true}   // true = 下一輪迴圈起不再送出輸入；false = 恢復
```

回應：`{"ok": true, "paused": true}`。

### `POST /api/shutdown`

關閉整個控制台伺服器（網頁右上角「結束控制台」按鈕就是送這個）：先回回應，再
立即停止正在跑的流程（等待它的 shutdown，最多 15 秒），最後停止 HTTP server。
背景用 `pythonw` 啟動、沒有 console 視窗可以按 Ctrl+C 時，就是用這個端點關掉。

回應：`{"ok": true, "message": "控制台即將關閉"}`。

### `POST /api/log/mark`

在 log 裡插一條分隔訊息（例如「測試開始」），方便之後回看：

```jsonc
{"text": "測試開始"}   // 可省略，預設「—— 手動標記 ——」
```
回應 `{"ok": true, "seq": 813}`。

---

## 7. Chrome

### `GET /api/chrome/targets`

等於命令列的 `--check`：列出目前 debug Chrome 的所有分頁。

```jsonc
{
  "ok": true,
  "port": 51234,
  "alive": true,
  "targets": [{"type": "page", "title": "グランブルーファンタジー", "url": "https://…", "id": "…"}]
}
```

沒有活著的 debug Chrome → `{"ok": true, "alive": false, "port": null, "targets": []}`
（**不是**錯誤；前端顯示「沒有偵測到 debug Chrome」即可）。

---

## 8. 前端需求（`webui/`）

單頁、深色系、桌機優先但手機可用的 RWD。分頁籤形式，至少四頁：

1. **控制**：開始／安全停止／立即停止／暫停；執行選項表單；狀態卡（階段、場數、回合、
   候選卡、輪詢次數、休息倒數、最近動作、最近錯誤）；停止現場摘要。
2. **日誌**：即時 tail（SSE）、搜尋框、級別過濾、自動捲動開關、清空顯示、
   切換「本次執行／整個 log 檔」、下載 log、插入標記。
3. **設定**：依 `schema` 分組渲染表單（含進階折疊區）、儲存／還原預設／匯出 JSON／匯入 JSON。
4. **說明**：簡短的用法與注意事項（不要最小化 Chrome、驗證頁會自動安全停止、
   debug port 等於本機完全控制那個 Chrome 等）。

硬性要求：

- 連線狀態燈（SSE 連上／斷線重連中）＋ 頂端固定的階段列。
- 所有時間顯示用 `HH:MM:SS`；倒數用 `mm:ss`。
- 日誌行依 level 上色（error 紅、warn 黃）；等寬字型。
- 停止後 `session.stop_requested` 要顯示「停止中…」而不是「已停止」。
- `state` 是唯一狀態來源；不要自己算累計數字。
- 不得使用 `eval`、不得 `innerHTML` 塞未轉義的使用者／遊戲文字（一律 `textContent`）。
- 無外部字型／圖示庫；圖示用 inline SVG 或 Unicode。
- 檔案：`webui/index.html`、`webui/app.js`、`webui/style.css`（可再拆 `webui/schema.js` 等）。
