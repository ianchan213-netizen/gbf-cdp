# GBF 自動刷本 —— CDP 版（唔搶滑鼠）

同 `gbf-auto`（真滑鼠／真鍵盤版）**完全獨立**嘅另一份實作。兩邊可以分開跑，
**但唔好同時開**：舊版會用真游標撳嘢，會同 CDP 版互相打架。

## 呢個版本點解唔會搶你隻滑鼠

| | 舊版 `gbf-auto` | 呢個 CDP 版 |
|---|---|---|
| 滑鼠輸入 | `SetCursorPos` + `mouse_event`（郁實體游標） | `Input.dispatchMouseEvent`（只送事件去頁面） |
| 需要前景窗 | 要，會搶焦點 | 唔需要，唔搶焦點 |
| 讀遊戲狀態 | PowerShell UIA 讀文字 + 睇截圖估 HP 條 | `Runtime.evaluate` **直接讀 DOM** |
| 睇畫面 | `ImageGrab` 影你成個屏幕 | `Page.captureScreenshot` 淨係拎網頁畫面 |
| 更新頁面 | F5／Ctrl+R 真鍵盤 | `Page.reload` |
| 返列表 | 用 UIA 撳書籤「本」 | `Page.navigate` 去列表 URL |

全程冇一個動作會移動你部機嘅游標，所以你可以照用部機做其他事。

## 需求

同舊版一樣，只需要 Pillow + numpy，**冇新增任何 pip 套件**
（WebSocket 客戶端用標準庫自己砌，見 `cdp.py`）。

## 用法

1. 雙擊 `GBF自動刷本CDP.bat`
2. 腳本會自己開一個帶**隨機 debug port** 嘅 Chrome（用 `chrome-profile/` 呢個獨立 profile）
   → 連去 GBF 分頁 → 清未確認バトル → 開始刷
3. 停止：console 按 `Ctrl+C`（或者直接關 console；Chrome 會跟住閂）

**桌面捷徑**：已經幫你建好 `桌面\GBF 自動刷本 CDP.lnk`（指向呢個 bat、用 Chrome 圖示）。
如果冇咗，可以自己拉個捷徑，或者右鍵 bat → 傳送到 → 桌面（建立捷徑）。

### ⚠️ .bat 有兩個實測坑（已修正）

1. **行尾一定要 CRLF**：UTF-8 + LF 嘅 `.bat` 會令 cmd.exe 解析亂碼
   （實測會出 `'d' is not recognized...` 之類），所以 repo 加咗
   `.gitattributes`（`*.bat text eol=crlf`）防止再走樣。
2. **`py -3` 唔一定係你想要嗰個 Python**：本機實測 `py -3` → Python **3.15**，
   嗰個**冇裝 numpy/PIL**；有裝嘅係 `python` → Python 3.12。
   所以 bat 而家會**逐個候選 interpreter 試 `import numpy, PIL`**，
   揀第一個真係裝好嘅（唔再盲信 `py -3`）。

⚠️ 唔好將 Chrome 視窗**最小化**（rAF 會停、畫面唔更新）；擺後面、擺另一邊、
擺螢幕外都冇問題（實測 `visibilityState` 保持 visible、timer 同畫面都照跑）。

### 常用參數

```bat
:: 校準／檢查：只讀畫面印狀態，唔送任何輸入
python gbf_cdp.py --dry

:: 連去自己開嘅 debug Chrome
chrome.exe --remote-debugging-port=51234 --user-data-dir="D:\chrome-gbf" https://game.granbluefantasy.jp/
python gbf_cdp.py --port 51234

:: 睇下有幾多個 Chrome 分頁
python gbf_cdp.py --check

:: 開場唔清未確認バトル
python gbf_cdp.py --no-cleanup

:: 自己指定列表 URL
python gbf_cdp.py --list-url "https://game.granbluefantasy.jp/#quest/assist"
```

## ⚠️ 兩個一定要知嘅實測限制

### 1. Chrome 唔准用「預設 profile」開 remote debugging

現代 Chrome（實測 159）會直接拒絕：

```
DevTools remote debugging requires a non-default data directory.
Specify this using --user-data-dir.
```

就算你明示 `--user-data-dir` 指向預設路徑都一樣拒絕。所以 CDP 版一定要用
**獨立 profile 資料夾**：`gbf-cdp/chrome-profile/`（已經設定好，登入狀態都 copy 咗過去）。

- **唔使重新登入**：`chrome-profile/` 已經有 cookie，日後照用
- 如果登入過期，腳本會停低並叫你人手喺嗰個 Chrome 窗登入一次
  （偵測到「ログインするアカウントを選択してください」／「ゲーム初期設定」就會 `return`）
- 你原本嘅 Chrome（預設 profile）可以照開，兩個 profile 唔會撞

### 2. 未確認バトル（**舊版最易玩死帳號嘅坑**）

遊戲寫明：**未確認バトル 5 件以上，就唔可以參加任何 multi battle**
（會彈「未確認バトルを確認して下さい。」，參加 raid 會失敗）。

入完 raid 打過之後走人，raid 之後結束就會變「未確認」。舊版冇處理，會一路累積。
CDP 版：

- 一見到嗰個彈窗 → 撳 OK → 去 `#quest/assist/unclaimed` 逐件清
- 開場自動清一次（`CFG['unclaimed_every']`）
- 每打 2 場自動清一次
- 清嘅方法：開每件嘅結果頁（開過就當確認，獎勵入帳），再撳「救援依頼一覧へ」

實測：本機測試期間就係因為呢個原因被鎖參戰，清完 6 件之後即刻回復正常。

## 實測校準記錄（2026-12，Chrome 159 / DPI 96）

| 項目 | 實測值 |
|---|---|
| Chrome 窗 | 598×1004（實體） |
| 頁面 zoom | 90%（`devicePixelRatio` = 0.9） |
| viewport（CSS px） | 646×972 |
| 工具列高度 | ≈115 px |
| 更新掣 | `.btn-search-refresh` (502, 297) |
| 設定4 | `.btn-search-switch.slot4` (475, 378) |
| 卡片 | `div.btn-multi-raid`，高 121、間距 129 |
| HP% | `.prt-raid-gauge-inner` 嘅 `style="width: NN%"` |
| 人數 | `.prt-flees-in` 文字（例：「3/6」） |
| 倒數 | `.prt-remaining-time` |
| **回合數** | `#js-turn-num-count > div` 嘅 class `num-infoN`（TURN1→`num-info1`） |
| FULL 掣 | `.btn-auto` (124, 415)；實測 (101,380) 會撳到上面嘅 `prt-info-mask` |
| 標準 OK／閉じる | `.btn-usual-ok` / `.btn-usual-close` |
| 圖像掣（冇文字） | `[data-buton-name="救援依頼一覧へ"]`（遊戲自己嘅拼法，`buton`） |
| full-auto 出招 | 實測約 **15 秒**（唔係 5 秒） |
| 回合自然轉 | 實測 **45–50 秒** |

用 `--dry` 可以隨時印返 viewport／卡片／各種掣嘅位置再校。

## 安全設計（反偵測考量）

- **唔會呼叫 `Runtime.enable` / `Page.enable`**
  `Runtime.enable` 會裝 console 攔截器，係最經典嘅「有 CDP 掛住」偵測手法。
  本版用到嘅 `Runtime.evaluate`、`Input.dispatchMouseEvent`、`Page.captureScreenshot`、
  `Page.getLayoutMetrics`、`Page.reload`、`Page.navigate` **全部唔 enable domain 都用得**。
- **唔會加 `--enable-automation`**，所以冇「Chrome is being controlled…」橫額，
  `navigator.webdriver` 亦維持 false
- **debug port 每次隨機**（20000–60000，開之前會探測佔用），唔用 `9222`
- 冇 headless、冇 Puppeteer／Selenium、冇改 UA、冇 JS 注入
- 滑鼠係 `mouseMoved` → `mousePressed` → `mouseReleased` 完整序列（有 hover、有抖動、
  有弧度路徑），事件係 `isTrusted: true`（離線測試有驗）
- 唔用 `element.click()`／`dispatchEvent()`（`isTrusted: false`，最易被捉）
- 一見到 CAPTCHA 字樣即刻停止所有輸入，儲存 `captcha_stop.png`

⚠️ localhost 嘅 debug port 等於俾任何本機程式完全控制嗰個 Chrome。唔用就閂咗個 Chrome。

## 流程（同舊版一致）

1. 「救援依頼一覧」撳更新
2. HP 門檻揀卡：`count ≤2 → HP ≥50`；`3–4 → HP ≥70`；`5 → HP ≥90`；`6/6` 跳過；
   `1/6` 且 `HP ≥90` 優先；掃到底先決定
3. 撳卡 → サポーター畫面 OK → 入戰鬥
4. 等 `.btn-auto` 出現 → `Page.reload` 清入場動畫 → 撳 FULL
5. 等回合由 N 變 N+1（讀 DOM）或者出現結算 → 返列表
6. 重複；每 2 場清一次未確認バトル
7. 「最大3つ」→ OK → 休息 175–200 秒 → 返列表

## 檔案

| 檔案 | 用途 |
|---|---|
| `gbf_cdp.py` | 主程式（遊戲流程 + CDP 輸入／DOM 讀取） |
| `cdp.py` | 標準庫 WebSocket + CDP client、Chrome 探測／啟動、書籤讀取 |
| `ref_turn1.png` | TURN 標籤模板（後備用；主流程已改用 DOM 讀回合） |
| `chrome-profile/` | 獨立 Chrome profile（登入狀態；唔入 git） |
| `GBF自動刷本CDP.bat` | 入口 |
| `tests/test_cdp.py` | 24 個離線測試（假 WebSocket server，唔需要 Chrome 同遊戲） |
| `tests/live_selftest.py` | 真實 Chrome 整合測試（headless／`--headed` 離屏） |

## 測試

```bat
python -m unittest discover -s tests -v    :: 離線，24 項
python tests/live_selftest.py              :: 真 Chrome，headless
python tests/live_selftest.py --headed     :: 真 Chrome，真窗（擺螢幕外）
```

`live_selftest` 實測 27–28 項全過，包括：CDP 派嘅滑鼠事件係 `isTrusted: true`、
截圖大細 == viewport 大細、非前景時畫面照更新。

## 備註

- 只供個人備份／研究用途；自動化違反遊戲條款，風險自負。
- `gbf_cdp.log` 係運行 log；`_page.png`／`debug_*.png`／`captcha_stop.png` 係除錯截圖，唔入 repo。
- `.debug_port` 記住上次開嘅 debug port，方便重跑時沿用同一個 Chrome。
- Chrome 會跟住 console 一齊閂（detach 唔成功）；呢個係預期行為。
