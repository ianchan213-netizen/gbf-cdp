# GBF 自動刷本 —— CDP 版（不搶滑鼠）

與 `gbf-auto`（真滑鼠／真鍵盤版）**完全獨立**的另一份實作。兩邊可以分開執行，
**但不要同時開啟**：舊版會用真游標點擊，會與 CDP 版互相衝突。

## 這個版本為什麼不會搶你的滑鼠

| | 舊版 `gbf-auto` | 這個 CDP 版 |
|---|---|---|
| 滑鼠輸入 | `SetCursorPos` + `mouse_event`（移動實體游標） | `Input.dispatchMouseEvent`（只送事件到頁面） |
| 需要前景視窗 | 要，會搶焦點 | 不需要，不搶焦點 |
| 讀遊戲狀態 | PowerShell UIA 讀文字 + 看截圖估 HP 條 | `Runtime.evaluate` **直接讀 DOM** |
| 看畫面 | `ImageGrab` 拍攝你整個螢幕 | `Page.captureScreenshot` 只取網頁畫面 |
| 更新頁面 | F5／Ctrl+R 真鍵盤 | `Page.reload` |
| 返回列表 | 用 UIA 點擊書籤「本」 | `Page.navigate` 到列表 URL |

全程沒有任何動作會移動你機器的游標，所以你可以照樣用電腦做其他事。

## 需求

與舊版一樣，只需要 Pillow + numpy，**沒有新增任何 pip 套件**
（WebSocket 客戶端用標準庫自己寫，見 `cdp.py`）。

## 用法

1. 雙擊 `GBF自動刷本CDP.bat`
2. 腳本會自己開一個帶**隨機 debug port** 的 Chrome（用 `chrome-profile/` 這個獨立 profile）
   → 連線到 GBF 分頁 → 清未確認バトル → 開始刷
3. 停止：console 按 `Ctrl+C`（或者直接關 console；Chrome 會跟著關閉）

**桌面捷徑**：已經幫你建好 `桌面\GBF 自動刷本 CDP.lnk`（指向這個 bat、用 Chrome 圖示）。
如果沒有了，可以自己拉一個捷徑，或者右鍵 bat → 傳送到 → 桌面（建立捷徑）。

### ⚠️ .bat 有兩個實測坑（已修正）

1. **行尾一定要 CRLF**：UTF-8 + LF 的 `.bat` 會讓 cmd.exe 解析亂碼
   （實測會出現 `'d' is not recognized...` 之類），所以 repo 加了
   `.gitattributes`（`*.bat text eol=crlf`）防止再次變樣。
2. **`py -3` 不一定是你要的那個 Python**：本機實測 `py -3` → Python **3.15**，
   那個**沒有裝 numpy/PIL**；有裝的是 `python` → Python 3.12。
   所以 bat 現在會**逐個候選 interpreter 試 `import numpy, PIL`**，
   選擇第一個真的裝好的（不再盲信 `py -3`）。

⚠️ 不要將 Chrome 視窗**最小化**（rAF 會停、畫面不更新）；放到後面、放到另一邊、
放到螢幕外都沒有問題（實測 `visibilityState` 保持 visible、timer 和畫面都照常運作）。

### 常用參數

```bat
:: 校準／檢查：只讀畫面印狀態，不送任何輸入
python gbf_cdp.py --dry

:: 連線到自行開啟的 debug Chrome
chrome.exe --remote-debugging-port=51234 --user-data-dir="D:\chrome-gbf" https://game.granbluefantasy.jp/
python gbf_cdp.py --port 51234

:: 查看有多少個 Chrome 分頁
python gbf_cdp.py --check

:: 開場不清未確認バトル
python gbf_cdp.py --no-cleanup

:: 自己指定列表 URL
python gbf_cdp.py --list-url "https://game.granbluefantasy.jp/#quest/assist"
```

## ⚠️ 兩個一定要知道的實測限制

### 1. Chrome 不准用「預設 profile」開 remote debugging

現代 Chrome（實測 159）會直接拒絕：

```
DevTools remote debugging requires a non-default data directory.
Specify this using --user-data-dir.
```

就算你明示 `--user-data-dir` 指向預設路徑都一樣拒絕。所以 CDP 版一定要用
**獨立 profile 資料夾**：`gbf-cdp/chrome-profile/`（已經設定好，登入狀態也都 copy 過去了）。

- **不用重新登入**：`chrome-profile/` 已經有 cookie，日後照樣使用
- 如果登入過期，腳本會停下來並叫你手動在那個 Chrome 視窗登入一次
  （偵測到「ログインするアカウントを選択してください」／「ゲーム初期設定」就會 `return`）
- 你原本的 Chrome（預設 profile）可以照開，兩個 profile 不會相撞

### 2. 未確認バトル（**舊版最容易導致帳號被鎖的陷阱**）

遊戲寫明：**未確認バトル 5 件以上，就不能參加任何 multi battle**
（會彈「未確認バトルを確認して下さい。」，參加 raid 會失敗）。

進入 raid 打過之後離開，raid 之後結束就會變成「未確認」。舊版沒有處理，會不斷累積。
CDP 版：

- 一見到那個彈窗 → 點擊 OK → 去 `#quest/assist/unclaimed` 逐件清
- 開場自動清一次（`CFG['unclaimed_every']`）
- 每打 2 場自動清一次
- 清的方法：開每件的結果頁（開過就當確認，獎勵入帳），再點擊「救援依頼一覧へ」

實測：本機測試期間就是因為這個原因被鎖參戰，清完 6 件之後立即回復正常。

## 實測校準記錄（2026-12，Chrome 159 / DPI 96）

| 項目 | 實測值 |
|---|---|
| Chrome 窗 | 598×1004（實體） |
| 頁面 zoom | 90%（`devicePixelRatio` = 0.9） |
| viewport（CSS px） | 646×972 |
| 工具列高度 | ≈115 px |
| 更新按鈕 | `.btn-search-refresh` (502, 297) |
| 設定4 | `.btn-search-switch.slot4` (475, 378) |
| 卡片 | `div.btn-multi-raid`，高 121、間距 129 |
| HP% | `.prt-raid-gauge-inner` 的 `style="width: NN%"` |
| 人數 | `.prt-flees-in` 文字（例：「3/6」） |
| 倒數 | `.prt-remaining-time` |
| **回合數** | `#js-turn-num-count > div` 的 class `num-infoN`（TURN1→`num-info1`） |
| FULL 按鈕 | `.btn-auto` (124, 415)；實測 (101,380) 會點擊到上面的 `prt-info-mask` |
| 標準 OK／閉じる | `.btn-usual-ok` / `.btn-usual-close` |
| 圖像按鈕（沒有文字） | `[data-buton-name="救援依頼一覧へ"]`（遊戲自己的拼法，`buton`） |
| full-auto 出招 | 實測約 **15 秒**（不是 5 秒） |
| 回合自然轉 | 實測 **45–50 秒** |

用 `--dry` 可以隨時重新印出 viewport／卡片／各種按鈕的位置再校準。

## 安全設計（反偵測考量）

- **不會呼叫 `Runtime.enable` / `Page.enable`**
  `Runtime.enable` 會裝 console 攔截器，是最經典的「有 CDP 掛著」偵測手法。
  本版用到的 `Runtime.evaluate`、`Input.dispatchMouseEvent`、`Page.captureScreenshot`、
  `Page.getLayoutMetrics`、`Page.reload`、`Page.navigate` **全部不 enable domain 也能使用**。
- **不會加 `--enable-automation`**，所以沒有「Chrome is being controlled…」橫額，
  `navigator.webdriver` 亦維持 false
- **debug port 每次隨機**（20000–60000，開之前會探測佔用），不用 `9222`
- 沒有 headless、沒有 Puppeteer／Selenium、沒有改 UA、沒有 JS 注入
- 滑鼠是 `mouseMoved` → `mousePressed` → `mouseReleased` 完整序列（有 hover、有抖動、
  有弧度路徑），事件是 `isTrusted: true`（離線測試有驗證）
- 不用 `element.click()`／`dispatchEvent()`（`isTrusted: false`，最容易被抓到）
- 一見到 CAPTCHA 字樣立即停止所有輸入，儲存 `captcha_stop.png`

⚠️ localhost 的 debug port 等於讓任何本機程式完全控制那個 Chrome。不用就關掉那個 Chrome。

## 流程（與舊版一致）

1. 「救援依頼一覧」點擊更新
2. HP 門檻選擇卡片：`count ≤2 → HP ≥50`；`3–4 → HP ≥70`；`5 → HP ≥90`；`6/6` 跳過；
   `1/6` 且 `HP ≥90` 優先；掃到底再決定
3. 點擊卡片 → サポーター畫面 OK → 進入戰鬥
4. 等 `.btn-auto` 出現 → `Page.reload` 清入場動畫 → 點擊 FULL
5. 等回合由 N 變 N+1（讀 DOM）或者出現結算 → 返回列表
6. 重複；每 2 場清一次未確認バトル
7. 「最大3つ」→ OK → 休息 175–200 秒 → 返回列表

## 檔案

| 檔案 | 用途 |
|---|---|
| `gbf_cdp.py` | 主程式（遊戲流程 + CDP 輸入／DOM 讀取） |
| `cdp.py` | 標準庫 WebSocket + CDP client、Chrome 探測／啟動、書籤讀取 |
| `ref_turn1.png` | TURN 標籤模板（後備用；主流程已改用 DOM 讀回合） |
| `chrome-profile/` | 獨立 Chrome profile（登入狀態；不納入 git） |
| `GBF自動刷本CDP.bat` | 入口 |
| `tests/test_cdp.py` | 24 個離線測試（假 WebSocket server，不需要 Chrome 和遊戲） |
| `tests/live_selftest.py` | 真實 Chrome 整合測試（headless／`--headed` 離屏） |

## 測試

```bat
python -m unittest discover -s tests -v    :: 離線，24 項
python tests/live_selftest.py              :: 真 Chrome，headless
python tests/live_selftest.py --headed     :: 真 Chrome，真窗（放到螢幕外）
```

`live_selftest` 實測 27–28 項全過，包括：CDP 送出的滑鼠事件是 `isTrusted: true`、
截圖大小 == viewport 大小、非前景時畫面照常更新。

## 備註

- 只供個人備份／研究用途；自動化違反遊戲條款，風險自負。
- `gbf_cdp.log` 是執行 log；`_page.png`／`debug_*.png`／`captcha_stop.png` 是除錯截圖，不納入 repo。
- `.debug_port` 記住上次開的 debug port，方便重跑時沿用同一個 Chrome。
- Chrome 會跟著 console 一起關閉（detach 不成功）；這是預期行為。
