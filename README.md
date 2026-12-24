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

:: 結束時保留 debug Chrome（預設只會關掉「本次啟動」的那一個）
python gbf_cdp.py --keep-chrome

:: 安全停止時額外跳一個 MessageBox（預設只有音效＋console）
python gbf_cdp.py --notify

:: 打到 1 場就正常結束（0 = 不限；做有界測試用，會走完整的收尾流程）
python gbf_cdp.py --max-battles 1

:: 關掉長動畫跳過（預設是開啟的，見下節）
python gbf_cdp.py --no-skip-cutin
```

## 控制台（Web UI）

不想記參數、想邊看日誌邊調的話，用控制台：

```bat
:: 推薦：雙擊 GBF控制台.vbs（完全不會出現 console 視窗）
:: 或雙擊 GBF控制台.bat（短暫閃一下 cmd 視窗就自動消失）
:: 或者直接跑：
python gbf_webui.py
```

伺服器只綁 `127.0.0.1`，啟動時會把帶**隨機權杖**的網址自動開在瀏覽器，也會寫進
`webui_url.txt`（分頁不小心關掉時可以再複製回來）。直接跑 `python gbf_webui.py`
還會在 console 印出：

```
====================================================================
 GBF 控制台
   網址：http://127.0.0.1:8760/?t=<隨機權杖>
   （這條網址帶有存取權杖，等於本機控制權，請不要貼給別人）
   停止伺服器：Ctrl+C
====================================================================
```

![控制台狀態頁](webui/shots/status.png)

> 用 `GBF控制台.bat`／`GBF控制台.vbs` 啟動時是背景的 `pythonw.exe`，**沒有 console
> 視窗**；要關掉整個控制台，請按網頁右上角的「**結束控制台**」（正在跑的工作會先立即
> 停止），或到工作管理員結束 `pythonw.exe`。
>
> 如果雙擊 `.bat`／`.vbs` 跳出「**打開文件 - 安全警告**」：
> - 一般是 Windows 對「從網路下載的檔案」加的 Mark-of-the-Web。對下載的 zip 先右鍵 →
>   內容 → 解除封鎖再解壓，或在此資料夾的 PowerShell 執行
>   `Get-ChildItem -Recurse -File | Unblock-File`。
> - **在 DeepSeek Harness 的 `default-workspace` 裡**：整個資料夾被 sandbox 標成
>   `Mandatory Label\Low Mandatory Level`，Windows 會把裡面雙擊的 `.bat`／`.vbs`
>   當成 Internet zone（沒有 Zone.Identifier，`Unblock-File` 也無效）。請用桌面的
>   **「GBF 控制台」捷徑**（直接跑 `pythonw.exe "gbf_webui.py"`，不經過 workspace
>   裡的腳本），或把 repo 移到一般（非 Low integrity）資料夾。

| 頁面 | 內容 |
|---|---|
| 控制 | 開始／安全停止／立即停止／暫停、單次／循環流程「執行一輪／循環執行」、救援設定 1／2／3／4、執行選項、即時狀態（階段、救援設定、場數、回合、候選卡、輪詢次數、innerText 次數、長動畫跳過、休息倒數、最近動作／錯誤、Chrome 連線）、停止現場、最近 20 筆動作 |
| 日誌 | SSE 即時日誌（搜尋、級別過濾、自動捲動、下載 log、搜尋整份 log 檔、插入標記） |
| 設定 | 47 個設定欄位（依分組、校準用的座標收在「進階」折疊區）、儲存／還原預設／匯出／匯入 JSON |
| 說明 | 注意事項與快捷提示 |

![控制台日誌頁](webui/shots/log.png)
![控制台設定頁](webui/shots/config.png)

控制台背景使用本地圖檔 `webui/bg.png`：全頁固定背景上疊一層暗色漸層，卡片改用半透明
深色玻璃底＋背板模糊（`backdrop-filter`），並提高內文與輔助文字的對比，讓圖在卡片外
與卡片背後隱約可見，但不會擋字。圖片只經 `/static/bg.png` 由本機提供，沒有外部資源。

**「安全停止」與「立即停止」的差別**：

| 按鈕 | 行為 |
|---|---|
| 安全停止 | 這一輪做完，先回到「救援依頼一覧」再收尾（不會多留一件未確認バトル） |
| 立即停止 | 立刻中斷目前的等待（包含 175～200 秒的「最大3つ」休息），不再送出任何輸入，但仍走完整 shutdown |

「暫停」＝下一輪迴圈起不再送出新的輸入，連線與 Chrome 都保留，按「繼續」就恢復。

### 救援設定 1／2／3／4

在控制頁的「執行選項 → 救援設定」選 1、2、3 或 4，再按開始（執行中不能切換；
命令列版可用 `--assist-preset 1|2|3|4`）。

| 救援設定 | 選卡規則 |
|---|---|
| **1** | **更新完成後，第一張卡直接進**：不看 Raid 名稱、HP、人數，不排序、不逐頁掃描。快速輪詢只在名單更新後才接受新卡，避免點到更新前的舊卡。 |
| **2／3／4** | 各自使用自己的 Raid 名稱（全形／半形字母數字用 NFKC 正規化後比對，例如設定 `…HL` 可對到列表的 `…ＨＬ`）；HP 門檻以 6 人 raid 為基準、按 `.prt-flees-in` 的 `N/M` 容量換算（實測有 `/6`、`/18`、`/30`；30 人時上限 10、20 人，18 人時 6、12 人）：`≤ 2/6 → HP ≥50`、`≤ 4/6 → HP ≥70`、未滿員其餘 `HP ≥90`，**滿員（count ≥ 上限）跳過**；目前 1 人參戰且 `HP ≥90` 優先；掃到底再決定。 |

四種救援設定的戰鬥流程都一樣：目前隊伍進場 → サポーター OK → FULL AUTO。
更新按鈕、回列表、清未確認、休息與長動畫跳過也都沒有改。設定 1 只是把原本
更新後的固定等待與掃描換成輕量快速路徑；遊戲自己的刷新冷卻與網路時間仍然存在。

控制頁「執行選項」的所有欄位（救援設定、各勾選項、最多場數、debug port、列表 URL）
與單次／循環流程的「目標網址」會自動記在瀏覽器的 `localStorage`，重新整理或下次開啟
控制台會還原；按「開始」或單次／循環按鈕時也會再存一次。這個記憶只屬於同一個瀏覽器
與同一個控制台網址（含 port）；換 port、換瀏覽器或清除站點資料就不會沿用。

### 單次／循環流程（一鍵：進場 → FULL AUTO 到 TURN 2 → 撤退 → Next）

控制頁「單次／循環流程」卡片有 **「執行一輪」** 與 **「循環執行」** 兩個按鈕，上方
「目標網址」預設帶入 `https://game.granbluefantasy.jp/#quest/supporter/104061/3`，可自行
改成其他 `https://game.granbluefantasy.jp/#quest/supporter/<關卡ID>/<難度>`（兩個 ID 都要是數字；
不接受其他 host／http／query）。改好會和其他控制頁選項一起記住。每一輪做：

1. 先清空目前分頁，再重新開啟目標網址（避免舊頁面殘留）
2. 確認目標網址且畫面有「サポーター」才按目標關卡的 OK
   （由網址推導 `.btn-usual-ok[data-quest-id="<關卡ID>"][data-type-id="<難度>"]`，不用通用 OK／座標猜）
3. 戰鬥 URL 且 `.btn-auto` 可用 → 再確認一次 ready／TURN 才按 FULL AUTO，不用座標備援
4. 保持 FULL AUTO，等到戰鬥畫面的 TURN ≥ 2 才繼續；提前結算、超時或出現非預期彈窗就
   停止，不會開選單撤退
5. 看到 TURN 2 後 **`Page.reload` 停掉 FULL AUTO**，等回到可操作的 TURN ≥ 2 戰鬥畫面；
   reload 後若 menu 第一次點擊沒打開，會等它可點時重試（最多 30 秒）
6. 點右上角 menu → 點可見的 `.btn-withdrow` → 實測 quest 的撤退確認是
   `.pop-usual.pop-result-withdraw`（文字「撤退確認」「撤退した場合、…」），才按一次
   彈窗內的 `.btn-usual-ok`；其他彈窗一律不按
7. 實測確認撤退後 URL 仍是 `#raid/...`，但戰鬥 DOM 會切成
   `.prt-command-end.retire`（有 `.btn-result`）；看到這個就當撤退完成，不用等 URL 變走
8. 等 `.prt-command-end.retire .btn-result` 真的可點 —— 實測它就是畫面右側的
   「**Next ▶**」（按鈕本身沒有文字，不能用文字找）—— **按一次**，再等 URL 變成 GBF 的
   結果畫面 `#result/...`（實測立即是 `#result/<raid id>`，載入後變成
   `#result/empty/<raid id>`）。只按這一顆、只按一次；等不到可點的 Next，或按了之後
   等不到結果畫面，都中止，不補點也不改點別的東西
9. 循環模式：按完 Next 到結果畫面後，**直接回到同一個目標 supporter 網址**（第 1 步）
   繼續下一輪。若回到目標網址後等不到サポーター、找不到 OK 或等不到 FULL 可用的
   戰鬥畫面（即進場尚未觸發），才開啟 `https://game.granbluefantasy.jp/#result/empty/2093624658`
   重設後重試，**一直重複到真的再次進 boss 為止**。次數不固定，按「安全停止／立即停止」可中止重試。

「執行一輪」只做一次，按完 Next 停在結果畫面（不再開舊結果連結）；「循環執行」每輪
按完 Next 到結果畫面後，直接回目標 supporter 網址進下一輪，成功進到戰鬥才跑下一輪。
循環中按 **「安全停止」** 會等目前這一輪走到 TURN 2、撤退完、按完 Next 才停；按
**「立即停止」** 則立刻中止等待。任何一輪出現不確定的畫面就停止整個循環，不會盲目進下一輪。

安全限制：

- 與「開始」共用同一個執行鎖，跑本中按不到；開始前用 strict probe 檢查，頁面是
  戰鬥／結算、有彈窗、不是 GBF 分頁或 probe 讀取失敗都會拒絕，避免把正在打的戰鬥
  導航掉，也不把「讀不到」當成「不在戰鬥」
- 畫面上任何一步不確定就停手：等不到サポーター、找不到目標關卡的 OK、等不到 FULL、
  等不到 TURN 2、找不到可點的撤退、等不到真正的撤退確認彈窗、等不到撤退完成畫面的
  Next 或按下 Next 後等不到結果畫面，或出現其他彈窗，都不會盲目補點，也不會用座標
  fallback 或通用 OK 去猜；menu 被動畫遮罩（`active-mask`）擋住時只會在按鈕再次可點時重試
- 不執行開場清未確認、不進入正常刷本迴圈，也不沿用控制頁的 `dry run` 等選項
- 「立即停止」會立刻中止等待；「安全停止」會讓這個短流程做完目前這一輪，避免停在戰鬥中
- 這個按鈕會實際進場並撤退（可能消耗 AP、放棄該場獎勵），由使用者自己按

### 安全性

- 只綁 `127.0.0.1`，不對外網開放
- 每次啟動一組隨機 token，`/api/*` 全部要帶（除錯可以用 `--token` 固定）
- 另外檢查 `Host` 標頭（擋 DNS rebinding）與 POST 的 `Origin`（擋跨站請求）
- **沒有新增任何 pip 套件**：`http.server` + SSE；前端是純 HTML／CSS／vanilla JS，
  **沒有任何 CDN 或外部資源**，可以完全離線使用
- 完整 API 契約：[`webui/API.md`](webui/API.md)

### 控制台自己的參數

```bat
python gbf_webui.py --port 9000        :: 換 port（被占用會自動往下找）
python gbf_webui.py --no-browser       :: 不要自動開瀏覽器
python gbf_webui.py --config D:\gbf-config.json
python gbf_webui.py --verbose          :: 印出每個 HTTP 請求
```

> 一個 port 只會給一個控制台綁。已經有控制台在跑時，再開第二個會自動往下找
> （例如 8760 → 8761），不會兩台一起綁同一個 port。舊版在 Windows 上因為
> `SO_REUSEADDR` 允許兩個 console 共用同一個 port，瀏覽器可能被送到 token 不同的
> 那一台而看到 401；現在已改成每個 port 只准一個 console 綁。

> 控制台不會替你決定要不要開 Chrome：按「開始」之後走的是與命令列版**完全相同**的
> `gbf_cdp.run_session()`，參數也一一對應。

### 第一次使用（別人下載也一樣）

這份 repo **不含任何人的登入狀態**（`chrome-profile/`、`config.json`、log、截圖全部不納入 git）。
別人下載後第一次跑，流程是：

1. 雙擊 `GBF控制台.bat` → 瀏覽器開控制台。
2. 按「開始」→ 自動開一個帶 `chrome-profile/` 的 Chrome。**第一次會停在登入畫面**，
   控制台階段顯示「**需要手動登入**」並結束（不是「正常結束」也不是錯誤）——
   在那個 Chrome 視窗登入一次即可。
3. 登入後，**手動開一次「救援依頼一覧」**，再按「開始」。

之後就不用再登入了。回列表的網址會依序找：`--list-url`／控制台的「列表 URL」欄位 →
書籤「本」→ 啟動時那一頁 → 設定裡的「**後備列表網址**」
（預設 `https://game.granbluefantasy.jp/#quest/assist`）—— 所以全新的人也不會卡在
「不是列表頁 → 沒有列表 URL → 永遠回不去」的空轉。

⚠️ **救援設定 2／3／4 各自的「Raid 名稱」要對得上**：預設 2 是 `邂逅、黒銀の翼HL`、
3 是 `禁望：ナロフィルミダス`、4 是 `シエテＨＬ`（比對會做全形／半形正規化，設定的
`HL` 也對得上列表的 `ＨＬ`）。名字對不上時列表上就找不到候選 ——
日誌會連續印「沒有可打的候選」並列出它**實際看到的名字**，到「設定 → 目標」改對應的
「救援設定 N Raid 名稱」即可。救援設定 1 完全不看名稱，不需要改這一項。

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
| 救援設定分頁 | `.btn-search-switch.slot1`～`.slot4`（控制台可選 1～4） |
| 卡片 | `div.btn-multi-raid`，高 121、間距 129 |
| HP% | `.prt-raid-gauge-inner` 的 `style="width: NN%"` |
| 人數 | `.prt-flees-in` 文字（例：「3/6」「1/18」「5/30」）→ 目前人數／上限；滿員看 cap，不再固定 `/6` |
| 倒數 | `.prt-remaining-time` |
| **回合數** | `#js-turn-num-count > div` 的 class `num-infoN`（TURN1→`num-info1`） |
| FULL 按鈕 | `.btn-auto` (124, 415)；實測 (101,380) 會點擊到上面的 `prt-info-mask` |
| 標準 OK／閉じる | `.btn-usual-ok` / `.btn-usual-close` |
| 單次流程 サポーター OK | `.btn-usual-ok[data-quest-id="104061"][data-type-id="3"]`（2026-12-24 live DOM；按鈕本身沒有文字） |
| 戰鬥 menu | `.btn-raid-menu.menu`（頁面有重疊同 class 節點，逐一找可點的那個） |
| menu 撤退 | `.pop-raid-menu .btn-withdrow.btn-red-m`（2026-12-24 live DOM） |
| 撤退確認 | `.pop-usual.pop-result-withdraw`（文字是「撤退確認」「撤退した場合、…」）＋ `.btn-usual-ok` |
| 撤退完成 | URL 仍是 `#raid/...`，但已切到 `.prt-command-end.retire` |
| 撤退完成畫面的 Next | `.prt-command-end.retire .btn-result`（120×94，沒有文字；2026-12-24 live：中心 (484,392)）。按一次 → `#result/<raid id>` → `#result/empty/<raid id>`（「このバトルで獲得できる報酬はありません。」） |
| 進場未觸發時的重試結果連結 | `https://game.granbluefantasy.jp/#result/empty/2093624658`（只有循環中「回到 supporter 網址卻沒進場」才開來重設重試） |
| FULL AUTO 遮罩 | 行動動畫時 `active-mask` 會蓋住 menu；此時 `elementFromPoint` 不是 menu，必須等可點再重試 |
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
- 一見到驗證頁（見下一節）立即停止所有輸入，儲存完整案發現場

⚠️ localhost 的 debug port 等於讓任何本機程式完全控制那個 Chrome。不用就關掉那個 Chrome
（現在預設會自動關閉「本次啟動」的那一個，見下一節）。

## 本次強化（2026-12）

### A. 降低 CDP 呼叫量

舊版戰鬥等待迴圈每一輪打**兩次** `Runtime.evaluate`：一次 `document.body.innerText`
（會強制 layout，而且整頁文字要序列化過 WebSocket），一次讀回合數。每輪間隔
0.4–0.7 秒、最多跑 90 秒 —— 單場戰鬥約 **600 次 round-trip**。

現在合成單一 `PROBE_JS`，一次拿回：

| 欄位 | 意義 |
|---|---|
| `turn` | 現在第幾回合（`#js-turn-num-count` 的 `num-infoN`） |
| `ready` | `.btn-auto` 可見 = 可以出招 |
| `dialog` | `.btn-usual-ok` 可見 = 有彈窗 |
| `result` | URL 含 `result_multi` = 結算頁 |
| `url` | 目前網址（`result` 與驗證偵測都用得到，不必另外問） |
| `frames` | 所有 iframe 的 src |
| `marks` | 命中的驗證元件 selector |

只有 probe 說「畫面跳出東西」或每 `text_every`（預設 4）輪，才做一次昂貴的 innerText。
輪詢間隔也改成從 `poll_min`（0.3s）退避到 `poll_max`（0.9s）。
迴圈結束會印出實際次數，可以直接對照：

```
本場輪詢 48 次（其中 innerText 12 次）
```

### B-1. 驗證頁偵測（不再只看文字）

舊版只在 `innerText` 裡找 4 個英文字串，會被兩種情況繞過：驗證框其實在 **iframe** 裡
（`innerText` 讀不到），或是靠**字體替換／語系切換**讓文字對不上。

現在三層並用：

1. **文字**：`captcha` / `recaptcha` / `hcaptcha` / `cf-challenge` /
   `just a moment` / `checking your browser` / `verify you are human` /
   `ロボットではありません` / `人機驗證` / `驗證碼` / `請完成驗證` …等
2. **網址特徵**（URL 與 iframe src 都套）：`challenges.cloudflare.com`、
   `/cdn-cgi/challenge-platform`、`geo.captcha-delivery.com`、`/_sec/cp_challenge/`、
   `perimeterx`、`datadome`、`recaptcha`、`hcaptcha`、`access-verification`
3. **DOM 節點**：`[class*=captcha]`、`[id*=captcha]`、`[data-sitekey]`、
   `.g-recaptcha`、`#cf-wrapper`、`#challenge-form`

另外 `wait_battle_ready()`（等 FULL 出現的那 45 秒）以前**完全不檢查**驗證頁，
現在也納入了。

### B-2. 不可逆失敗的斷路器

舊版外層 `except Exception` 是「記錄 → 睡 0.5–2 秒 → 繼續」，沒有任何計數，
所以被登出或網路斷掉就是**無限重試**。現在三個獨立計數，超過門檻就進入安全停止：

| 狀況 | 門檻 | 停止後 `kind` |
|---|---|---|
| 未預期例外 | 連續 8 次 | `error` |
| 一直不是 GBF 分頁 | 連續 10 次 | `offpage` |
| CDP 重新連線失敗 | 連續 3 次 | `disconnect` |
| 偵測到驗證頁 | 立即 | `captcha` |

### C. Chrome 生命週期

`launch_chrome()` 開出去的 process 現在會被記下來，結束時（含 Ctrl+C／SIGTERM／
`--check`）先斷 WebSocket 再收拾**自己開的那一個**（Windows 用 `taskkill /T` 連子
process 一起收）。

- **沿用既有 Chrome 時不會誤殺**：單一實例交棒的情況下，我們 spawn 的 process
  早就結束了，`poll()` 不是 `None` 就什麼都不做
- `--keep-chrome` 可以完全跳過清理，維持舊行為

debug port 也明確加上 `--remote-debugging-address=127.0.0.1`（實測 `netstat` 確認
只有 loopback 在聽，沒有 `0.0.0.0`）。

### D. 安全停止的完整案發現場

觸發停止時除了截圖，還會寫一份 JSON（`captcha_stop.json`／`stop_<kind>.json`）：
當下 URL、標題、時間戳、viewport、已打場數、冷卻參數、**最近 20 個動作摘要**，
同時發出本機通知（console bell ＋ Windows 系統嗶聲；`--notify` 可加跳 MessageBox）。

連 CDP 已經斷線、截圖失敗時，JSON 一樣會寫出來 —— 不然就查不到原因了。

## 後續修正（R1 / R2）

### R1. 只點「真的點得到」的元素

舊版 `FIND_JS` / `POINT_JS` / `CARDS_JS` 只看 `getBoundingClientRect()` 的尺寸。
但 `opacity: 0`、`pointer-events: none`、被兄弟節點蓋住、或躲在 `aria-hidden` 子樹
裡的元素**一樣有尺寸** —— 腳本會算出一個座標點下去，實際打到別的東西（或什麼都沒打到），
然後卡在重試迴圈。卡片掃描更嚴重：選中一張點不到的卡片，會讓主迴圈每次重選同一張。

現在共用兩個 JS 檢查：

| 函式 | 檢查內容 | 用在哪 |
|---|---|---|
| `__visible(el)` | 尺寸、`display`、`visibility`、`pointer-events`、`opacity`、祖先的 `aria-hidden` / `inert` | 卡片掃描（`CARDS_JS`）—— 候選可能還在畫面外，不能做 hit-test |
| `__interactable(el)` | `__visible` **加上** `document.elementFromPoint()` hit-test | 所有「馬上要按下去」的目標 |

⚠️ **hit-test 不能只比對「目標自己」** —— 這是實測踩到的坑。GBF 的救援卡片結構是：

```
div.btn-multi-raid              ← 卡片本體
  ├─ div.prt-raid-gauge         ← 我們瞄準的 HP 條
  └─ div.prt-button-cover       ← 真正接收點擊的圖層（兄弟節點！）
```

`elementFromPoint()` 在 HP 條中心拿到的是 `.prt-button-cover`，跟 `.prt-raid-gauge`
是**兄弟**關係，所以 `hit === el || el.contains(hit)` 永遠不成立 —— 實測會讓
**28/28 次卡片點擊全部失敗**（`卡片 N 點不到`）。

所以 `__interactable` 會先用 `__owner()` 往上找出這個元素所屬的「可點擊單位」
（最近的 `<a>` / `<button>` / `<input>` / `<label>`，或 class 以 `btn` 開頭的容器），
再判斷 hit 是否落在那個單位裡面。這樣既容得下 GBF 的覆蓋層，又仍然擋得住
「被別的兄弟節點完全蓋住」的按鈕。

`tests/live_probe.py` 用真的誘餌驗證（透明 6×6 假按鈕、被兄弟節點蓋住的按鈕、
`aria-hidden` 子樹、透明誘餌卡片）。實測：**舊版會點到 (608, 123) 那個透明誘餌，
新版點到 (200, 150) 真的按鈕。**

另外用唯讀方式把正式版 JS 直接打到真的 GBF 頁面上確認過：`.btn-search-refresh`
`(502, 297)`、`.btn-search-switch.slot4` `(475, 378)` —— 與下面的校準記錄一致。

### R2. 不再往遊戲頁面寫全域變數

`reload_and_wait_battle()` 以前會在 `Page.reload` 前往頁面塞
`window.__gbfReloadMark = 1`，用來判斷是不是新 document。那是往別人的頁面寫東西，
可能跟遊戲自己的程式碼撞名。

現在改用 `performance.timeOrigin`（這個 document 開始導覽的時間戳；唯讀，而且每次
新 document 都會變），完全不需要寫任何東西到頁面。`test_cdp.py` 裡有一條結構性測試，
直接掃 `gbf_cdp.py` 確認不存在任何 `window.<name> =` 的寫入。

## R3（2026-12）：控制台與可控化改造

### R3-1. 真的叫得停：合作式停止與可中斷的等待

舊版只有 console 的 `Ctrl+C`，而且 `time.sleep(175~200)`（「最大3つ」休息）與
90 秒的戰鬥等待**完全無法中斷** —— UI 的停止鈕按下去要等三分鐘才有反應。

現在所有等待都走 `gbf_runtime.sleep_i()`：**固定分段**（每段 ≤ 0.25 秒）檢查停止
旗標，所以任何等待都能在 0.25 秒內回應。「立即停止」靠 `check_stop()` 在每個等待點
拋 `StopRequested`，一路回到 `run_session()` 收尾。

| | 舊版 | 現在 |
|---|---|---|
| `Ctrl+C` | 直接跳出（但換到別的執行緒就沒用） | 走完整收尾流程 |
| 別的執行緒叫停 | 做不到 | `safe`（做完這輪）／`now`（立刻）兩種 |
| 175~200 秒休息 | 無法中斷、也沒在檢查任何東西 | 每 0.25 秒檢查停止，**每 10 秒順便檢查一次驗證頁** |
| 暫停 | 沒有 | 有（下一輪迴圈起不再送輸入） |
| 停止後的現場 | 只有 `stop_*.json` 與 console | 同時推到 UI（`state.stop`）與即時日誌 |

> 休息期間檢查驗證頁是順手補上的洞：那正是閒置、請求量突然下降的時候，也是最容易
> 被丟驗證頁的時候 —— 舊版那 200 秒完全沒有在檢查。
>
> `sleep_i()` 刻意寫成「固定分段數」而不是「跑到 deadline 為止」：不只中斷更即時，
> 也不會因為時鐘被凍結（或測試把 `time.sleep` mock 掉）就無限打轉。

### R3-2. 降低 CDP 呼叫量與幾個實測抓到的問題

| 項目 | 舊版 | 現在 |
|---|---|---|
| `is_gbf_page()` | 兩次 `Runtime.evaluate`（先讀網址、再讀標題），而且每次點擊前後各呼叫一次 | 合併成一次（`page_info()`）→ **最熱的路徑砍半** |
| `PROBE_JS` | 每一輪都對同一段 50 行字串做 4 次 `.replace()`（一場約 50 輪） | 依「設定版本＋跳動畫開關」快取，編一次用到換設定為止 |
| viewport 快取 | 只在 `bind()` 時清掉 → **執行中把 Chrome 視窗拉大／縮小，點擊座標會一直被夾在舊尺寸** | probe 順便回報尺寸（與 `getLayoutMetrics` 同義），差超過 16px 就更新 |
| 日誌檔 | 每寫一行就 `open`/`close` 一次，而且檔案無限長大 | 單一句柄 ＋ 到 5 MB 輪替（保留 `.1`／`.2`） |
| 日誌級別 | 沒有 | 由 `log()` 的既有習慣自動分級（`！`→warn、`！！`／`ERR`→error），呼叫端一行都不用改 |
| `--check` | 沒有 debug Chrome 時會**順手開一個**再關掉 | 只查，不開（`chrome_targets()`） |
| 結束狀態 | 只有一個 `stopped` | `stopped`／`error` 分開，並留下 `reason` 給 UI |

### R3-3. 設定檔與線上編輯

設定的預設值現在住在 `gbf_config.py`（**唯一真相來源**），命令列版與 UI 共用同一份：

- `config.json`（不納入 git）只存**與預設不同**的欄位，方便手動編輯或砍掉重來
- 每個欄位都有 `group`／`label`／`help`／型別／範圍 → UI 的設定頁是 **schema 驅動**的，
  以後加新選項只要在 `gbf_config.py` 補一筆，前端完全不用改
- 驗證失敗會回 `{fields: {欄位: 訊息}}`，UI 標在對應欄位旁；**壞掉的 `config.json`
  只會讓那個欄位回到預設值並在日誌警告**，不會讓程式起不來
- 寫檔用 `os.replace()`（先寫 `.tmp` 再換），不會寫到一半就壞掉
- 設定的版本號只有一個來源 `RT.config_rev`（同時用來讓 `PROBE_JS` 快取失效）——
  之前一度有兩個版本號，測試立刻抓到它們會不同步

### R3-4. 「別人下載來用」的三個坑（實測後補的）

自己用沒問題，不等於別人下載也能用。實際模擬「全新 profile、沒有書籤、人在首頁」之後
抓到三個坑，都補掉了：

| 坑 | 以前的結果 | 現在 |
|---|---|---|
| 沒有書籤「本」、啟動時也不在列表頁 → `LIST_URL` 是 `None` | **無限空轉**：每 4 秒重複「不是列表 → 沒有列表 URL，無法返回」，永遠不會前進；而且 UI 根本沒有地方可以補 | 依序找：`--list-url`／列表 URL 欄位 → 書籤「本」→ 啟動那頁 → **後備列表網址**（預設 `#quest/assist`）；UI 的啟動選項也多了「列表 URL」欄位 |
| 全新 profile 沒有登入狀態，停在登入畫面 | 程式有停手，但 UI 的結束原因只寫「正常結束」，看不出是在等人 | 結束原因＝「**需要手動登入一次**…」、階段＝`needs_login`（`NeedsLogin` 例外，不會被當成錯誤重試 8 次） |
| 打的不是該救援設定設定的 Raid 名稱 → 一張候選都找不到 | 一直刷新，沒有明顯原因 | 每一輪印出「設定的 Raid 名稱（救援設定 N）＝…」與「**實際看到的名稱：…**」，連續 3／10／30 輪再加一句叫你去改對應設定；`view` 那行也帶上名稱了 |

另外 `python gbf_webui.py` 直接跑而沒裝 numpy／Pillow 時，本來會是一段 traceback，
現在是一句中文說明＋`pip install` 指令。

測試：`FreshUserTests` 10 項（離線，包含「模擬全新使用者不會再空轉」）。

## 長動畫跳過（**預設開啟**，`--no-skip-cutin` 可關）

full-auto 的自動召喚／技能有時動畫很長。偵測到 cut-in 就會 `Page.reload`，
直接抓伺服器已經算好的狀態。

### ⚠️ reload 之後一定要補按一次 FULL

實測 reload 會把遊戲退回「**等輸入**」的狀態（log 會顯示回合還是 1），
不在那裡補按 FULL，回合數字就永遠不會動，整場會空轉到 `battle_turn_wait` 逾時。

```
01:23:24 點擊 FULL (TURN 1)
01:23:44 長動畫跳過：畫面出現「ケーニヒ・ベシュテレン」 -> reload（第 1/3 次）
01:23:47   reload 後補按 FULL（TURN 1），從 reload 起算 3.0s     ← 回合還是 1
01:24:04 TURN 1 -> 2（回合已轉換）
```

這個坑我一開始踩過：少了補按，reload 後只會看到 37 秒空轉，很容易誤判成
「reload 本身很貴」。

### 實測

| FULL → 回合轉換 | 秒數 |
|---|---|
| 開啟（reload + 補按 FULL） | 38、40 |
| 關閉（`--no-skip-cutin`） | 27、46、48、49 |

樣本還小、變異也大（關閉那組有個 27 秒的離群值），所以數字僅供參考。

### 它在做什麼

- **偵測**：`PROBE_JS` 每一輪順便讀 `CFG['cutin_sels']` 的 `textContent`
  （實測 GBF 是 `DIV.txt-cutin-party` ← `DIV.prt-cutin`），**零額外 CDP 呼叫**
- **名字**放在 `CFG['anim_skip_markers']`，換隊伍直接改設定，不用改程式
- **為什麼不讀整頁 `innerText`**：那個 banner 只出現約 1 秒，而整頁採樣是每 4 輪一次
  （約 3.6 秒），幾乎一定漏掉；而且整頁 `textContent` 有 **5.2 MB**，不可能每輪算。
  讀單一小元素把偵測窗口放大到約 6 秒。
- **補按**：reload 後等 `.btn-auto` 出現（上限 `CFG['anim_skip_ready_wait']` = 20 秒）
  再按一次 FULL
- **備援**：等超過 `CFG['anim_skip_after']`（60 秒）還沒轉回合，也會 reload 一次
- **上限**：一場最多 reload `CFG['anim_skip_max']`（3）次，避免無限迴圈

## 流程

1. 在「救援依頼一覧」切到所選的救援設定 1／2／3／4，點擊更新
2. 救援設定 1：更新後第一張卡直接選；救援設定 2／3／4：依 Raid 名稱與 HP／人數門檻選卡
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
| `gbf_runtime.py` | 執行期狀態匯流排：日誌 ring buffer／訂閱、階段與統計、可中斷的等待、log 輪替 |
| `gbf_config.py` | 設定的唯一真相來源：預設值、schema（UI 設定頁靠它渲染）、驗證、`config.json` 讀寫 |
| `gbf_webui.py` | 控制台伺服器（`http.server` + SSE + token 驗證），**零新增 pip 套件** |
| `webui/` | 控制台前端（`index.html`／`app.js`／`style.css`／`bg.png`）與 API 契約 `API.md` |
| `ref_turn1.png` | TURN 標籤模板（後備用；主流程已改用 DOM 讀回合） |
| `chrome-profile/` | 獨立 Chrome profile（登入狀態；不納入 git） |
| `GBF自動刷本CDP.bat` | 入口（命令列版） |
| `GBF控制台.bat` | 入口（控制台版；用 `pythonw` 背景啟動、自動開瀏覽器，不保留 console 視窗） |
| `GBF控制台.vbs` | 無視窗啟動器：用隱藏視窗執行上面的 bat，連 cmd 閃一下都不會 |
| `config.json` | 你改過的設定（不納入 git） |
| `tests/test_cdp.py` | 117 個離線測試（假 WebSocket server，不需要 Chrome 和遊戲；含 10 個「全新使用者」） |
| `tests/test_webui.py` | 55 個控制台離線測試（真的起一個 localhost 伺服器來打） |
| `tests/live_selftest.py` | 真實 Chrome 整合測試（headless／`--headed` 離屏） |
| `tests/live_probe.py` | 真實 Chrome 驗證 `PROBE_JS` 的語法與行為（本機沒有 node，只能這樣驗） |
| `tests/live_webui.py` | 真實 Chrome 驗證控制台（headless、走真的 REST／SSE／前端渲染） |
| `tests/live_one_cycle.py` | 真實 Chrome + 假 GBF 頁面跑完整「進場→FULL→撤退→Next」單次與兩輪循環點擊流程 |

## 測試

```bat
python -m unittest discover -s tests -v    :: 離線，172 項（117 + 55）
python tests/live_selftest.py              :: 真 Chrome，headless（26 項）
python tests/live_selftest.py --headed     :: 真 Chrome，真窗（放到螢幕外）
python tests/live_probe.py                 :: 真 Chrome，驗 PROBE_JS、R1 誘餌與救援設定切換（38 項）
python tests/live_webui.py                 :: 真 Chrome，驗控制台、救援設定、單次／循環按鈕、可改網址與選項記憶（51 項）
python tests/live_webui.py --shots         :: 同上，額外把四個分頁截圖存到 temp
python tests/live_one_cycle.py             :: 真 Chrome，用本地假頁面跑完整單次＋兩輪循環流程（含 TURN 2 reload、確認彈窗與 Next，15 項）
```

`live_webui` 實測 **51/51** 全過，包括：頁面載入且**沒有任何 JS 例外或 console error**、
SSE 顯示已連線、後端 `RT.emit()` 的日誌即時出現在日誌頁、後端數字（場數／回合／輪詢
次數／Chrome port）即時反映到前端、閒置與執行中的按鈕 disable 狀態都對、設定頁渲染出
全部 47 個欄位（含「進階」折疊區）、休息倒數以 `mm:ss` 顯示、未知階段照樣顯示不爆、
「列表 URL」欄位填錯會在前端擋下、填對會跟著 `POST /api/start` 送出去，
救援設定下拉預設為 1，選 3 時也會跟著啟動請求送出。
控制頁選項也會寫入 `localStorage`，重新整理後救援設定 4、列表 URL、勾選項與最多場數
都成功還原。
「執行一輪」與「循環執行」按鈕在閒置時可按、執行中會停用，按下會單獨
`POST /api/one_cycle`，分別送出 `loop=false`／`loop=true` 與自訂目標網址
（不把控制頁的持久化選項混進去）；重新整理後自訂網址也會還原。

`live_one_cycle` 實測 **15/15** 全過：用真 headless Chrome 和 CDP 滑鼠事件，在本地假
GBF 頁面依序點擊サポーター OK → FULL → 等畫面轉到 TURN 2 → reload 停 FULL AUTO →
右上 menu → 撤退 → 確認 OK → 撤退完成畫面的 Next（`.prt-command-end.retire .btn-result`）
一次，到了結果畫面後，循環模式會直接回 supporter 網址再跑一輪（共兩輪，每輪 Next 各按
一次）；也確認狀態有跨 reload 保存、第一次 menu 點擊被遮罩接走後會重試、真正的 `.pop-result-withdraw` 確認
彈窗才按 OK、普通彈窗的 OK 不會被當成撤退確認、有重疊 menu 節點時仍找到真正可點的
那個，以及 popup 外層 `pointer-events:none` 不影響子按鈕。「進場未觸發才開結果連結
重試」則由離線 `OneCycleTests` 覆蓋。

`live_selftest` 實測 **26/26** 全過，包括：CDP 送出的滑鼠事件是 `isTrusted: true`、
截圖大小 == viewport 大小、`list_cards()` 解析出名稱／HP／人數、非前景時畫面照常更新。

`live_probe` 實測 **38/38** 全過，包括：`PROBE_JS` 是合法 JS 且執行得起來、
回合變化讀得到、彈窗與結算頁判定正確、**captcha iframe 與 `.g-recaptcha` 節點都抓得到**、
乾淨頁面不誤報、一次 `battle_state()` 確實只打 1 次 `Runtime.evaluate`、
以及 R1 的四種誘餌都會被正確跳過（而正常元素沒有被誤殺）、救援設定 1／2 的選中狀態
讀得到、實際用 CDP 點擊可切到設定 2 與設定 4、已在設定 2 時不重複點擊。

> 這支是這次新增的。原本的 `live_selftest.py` 在 DOM 改寫後就壞了（還在呼叫已經
> 不存在的 `read_layout()` / `scroll_down()` / `click(x, y)`），這次一併修好。

## 備註

- 只供個人備份／研究用途；自動化違反遊戲條款，風險自負。
- `gbf_cdp.log` 是執行 log；`_page.png`／`debug_*.png`／`captcha_stop.png` 是除錯截圖，
  `captcha_stop.json`／`stop_<kind>.json` 是停止時的案發現場，全部不納入 repo。
- `.debug_port` 記住上次開的 debug port，方便重跑時沿用同一個 Chrome
  （所以**上一次留下的 debug Chrome 會被沿用、不會被關掉**；只有「這次啟動的」才會在
  結束時被收掉，`--keep-chrome` 則是完全不關）。
