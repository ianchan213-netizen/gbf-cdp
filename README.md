# GBF 自動刷本 —— CDP 版（唔搶滑鼠）

同 `gbf-auto`（真滑鼠／真鍵盤版）**完全獨立**嘅另一份實作。兩邊可以分開跑，
**但唔好同時開**：舊版會用真游標撳嘢，會同 CDP 版互相打架。

## 呢個版本點解唔會搶你隻滑鼠

| | 舊版 `gbf-auto` | 呢個 CDP 版 |
|---|---|---|
| 滑鼠輸入 | `SetCursorPos` + `mouse_event`（郁實體游標） | `Input.dispatchMouseEvent`（只送事件去頁面） |
| 需要前景窗 | 要，會搶焦點 | 唔需要，唔搶焦點 |
| 讀文字 | PowerShell UIA（每次開一個 process） | `Runtime.evaluate` 讀 `innerText` |
| 讀座標 | PowerShell UIA `BoundingRectangle` | `getBoundingClientRect()` |
| 睇畫面 | `ImageGrab` 影你成個屏幕 | `Page.captureScreenshot` 淨係拎網頁畫面 |
| 更新頁面 | F5／Ctrl+R 真鍵盤 | `Page.reload` |
| 返列表 | 用 UIA 撳書籤「本」 | `Page.navigate` 去列表 URL |

全程冇一個動作會移動你部機嘅游標，所以你可以照用部機做其他事。

## 安裝

跟舊版一樣，只需要 Pillow + numpy，**冇新增任何 pip 套件**
（WebSocket 客戶端用標準庫自己砌，見 `cdp.py`）。

## 用法

1. **完全關閉 Chrome**（debug flag 要喺 Chrome 啟動時先加得到）
2. 開 GBF，入到「救援依頼一覧」畫面
3. 雙擊 `GBF自動刷本CDP.bat`
   - 會用**隨機 port**開一個帶 `--remote-debugging-port` 嘅 Chrome（沿用你本機 profile，
     所以登入狀態照舊），然後自己連去 GBF 分頁
4. 停止：console 按 `Ctrl+C`

Chrome 視窗**可以唔係前景**，但**唔好最小化**（Chrome 會將被遮住嘅窗當 occluded 而停 rendering，
截圖就會停）。Bat 已經加咗 `--disable-backgrounding-occluded-windows` 同
`--disable-features=CalculateNativeWinOcclusion` 減少呢個問題，但最小化仍然唔保證。

### 常用參數

```bat
:: 自己開 Chrome（例如想用獨立 profile），再叫腳本連過去
chrome.exe --remote-debugging-port=51234 --user-data-dir="D:\chrome-gbf"
python gbf_cdp.py --port 51234

:: 唔准自動開 Chrome
python gbf_cdp.py --no-launch

:: 校準：只讀畫面印狀態，唔送任何輸入（喺列表頁／TURN1 畫面各跑一次）
python gbf_cdp.py --dry

:: 睇下有幾多個 Chrome 分頁連得
python gbf_cdp.py --check

:: 自己指定列表 URL（唔想靠書籤「本」）
python gbf_cdp.py --list-url "https://game.granbluefantasy.jp/#raid_list"
```

## 安全設計（反偵測考量）

- **唔會呼叫 `Runtime.enable` / `Page.enable`**
  `Runtime.enable` 會裝 console 攔截器，係最經典嘅「有 CDP 掛住」偵測手法。
  本版用到嘅 `Runtime.evaluate`、`Input.dispatchMouseEvent`、`Page.captureScreenshot`、
  `Page.getLayoutMetrics`、`Page.reload`、`Page.navigate` **全部唔 enable domain 都用得**。
- **唔會加 `--enable-automation`**，所以唔會有「Chrome is being controlled…」橫額，
  `navigator.webdriver` 亦維持 false
- **debug port 隨機**（20000–60000，開之前會探測有冇被佔用），唔用 `9222`
  呢種會被 anti-bot 掃嘅固定 port
- 冇 headless、冇 Puppeteer／Selenium、冇改 UA、冇 JS 注入
- 滑鼠係 `mouseMoved` → `mousePressed` → `mouseReleased` 完整序列（有 hover、有抖動、
  有弧度路徑），事件係 `isTrusted: true`
- 唔用 `element.click()`／`dispatchEvent()`（`isTrusted: false`，最易被捉）
- 一見到「Access Verification」／CAPTCHA 字樣即刻停止所有輸入，儲存 `captcha_stop.png`

⚠️ localhost 嘅 debug port 等於俾任何本機程式完全控制嗰個 Chrome。唔用就閂咗個 Chrome。

## 同舊版共用嘅遊戲邏輯

- HP 門檻：`count ≤2 → HP ≥50`；`3–4 → HP ≥70`；`5 → HP ≥90`；`6/6` 跳過；
  `1/6` 且 `HP ≥90` 優先
- 由頂掃到底（捲到底先決定），再捲返去中意嗰格先撳
- 「最大3つ」彈窗：即刻撳 OK → 休息 175–200 秒（`CFG['max3_rest']`）→ 返列表
  （呢個檢查喺每次讀到文字都會做，唔會再空轉）
- 「終了しているマルチバトル」→ OK 再更新列表
- 「参戦人数上限」→ OK
- 勝利結算（バトルに勝利 → 獲得経験値 → QUEST RESULT → 救援依頼一覧へ）會自動行完
- FULL 後 5 秒冇轉回合 → `Page.reload` 再試；連續 15 次 unknown screen 就停手

## 座標校準

`CFG` 沿用舊版校好嘅**視窗相對**座標，送出前減 `CFG['page_top']`（預設 110）轉成
viewport 座標。所以：

- Chrome 視窗大細／DPI／Chrome 縮放改咗 → 要重新校（同舊版一樣）
- 用 `--dry` 睇：`viewport`、`layout`（倒數文字 y）、`hp_bands`（偵測到嘅 HP 條）、
  `view`（配對結果）、`turn_sim`（TURN1 應該接近 1.0）
- 如果 `hp_bands` 同 `layout` 差好遠，改 `CFG['hp_bar_offset']`
- 如果 TURN 判定唔準，改 `CFG['turn_ready_sim']`／檢查 `CFG['page_top']`

## 檔案

| 檔案 | 用途 |
|---|---|
| `gbf_cdp.py` | 主程式（遊戲流程 + CDP 輸入／讀畫面） |
| `cdp.py` | 標準庫 WebSocket + CDP client、Chrome 探測／啟動、書籤讀取 |
| `ref_turn1.png` | TURN 1 標籤模板（同舊版一樣） |
| `GBF自動刷本CDP.bat` | 入口 |
| `tests/test_cdp.py` | 離線測試（假 WebSocket server，唔需要 Chrome 同遊戲） |

## 離線測試

```bat
python -m unittest discover -s tests -v
```

## 真實 Chrome 整合測試（唔會碰你嘅遊戲／profile）

```bat
python tests/live_selftest.py            :: headless，唔會開任何窗
python tests/live_selftest.py --headed   :: 開真窗但擺喺螢幕外（-4000,-4000）
```

會開一個**獨立 temp profile** 嘅 Chrome，載入本地 `file://` 測試頁，行 27–28 項檢查：
handshake、`/json/list` 搵 target、`Runtime.evaluate`、`Page.captureScreenshot`、
`Input.dispatchMouseEvent`（一定要 `isTrusted:true`）、`gbf_cdp` 各函數、捲動、
reload、CAPTCHA 唔誤報，以及**背景時畫面仲有冇更新**。

實測結果（Chrome 159，2026-12）：

- 全部 27 項通過（headless 同 headed 都係）
- CDP 派嘅滑鼠事件係 `isTrusted: true`，序列 `mousemove → mousedown(buttons=1) → mouseup(buttons=0) → click`
- 截圖大細 == viewport 大細（所以圖上 pixel == click 座標）
- 視窗擺喺螢幕外（唔係前景）時：`visibilityState: visible`、`setInterval` 冇被節流、
  `requestAnimationFrame` 照跑、兩次截圖內容唔同 → **可以邊掛邊用部機**
- ⚠️ **視窗縮到最細**時：`rAF` 會停（`+0`）→ 畫面唔再更新。所以**唔好最小化**，
  擺後面／擺另一邊／擺螢幕外都冇問題

## 備註

- 只供個人備份／研究用途；自動化違反遊戲條款，風險自負。
- `gbf_cdp.log` 係運行 log；`debug_*.png`／`captcha_stop.png` 係除錯截圖，唔入 repo。
- `.debug_port` 記住上次開嘅 debug port，方便重跑時沿用同一個 Chrome。
