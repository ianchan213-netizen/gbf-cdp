@echo off
chcp 65001 >nul
title GBF 控制台 (CDP)
cd /d "%~dp0"

for %%F in ("gbf_webui.py" "gbf_cdp.py" "cdp.py" "gbf_config.py" "gbf_runtime.py" "ref_turn1.png" "webui\index.html") do (
  if not exist "%%~F" (
    echo Missing file: %%~F
    pause
    exit /b 1
  )
)

rem 逐個候選 interpreter 試，選擇第一個真的有 numpy + PIL 的
rem （本機實測：py -3 會選到 Python 3.15，那個沒有裝 numpy；python 是 3.12 有裝）
set "PYCMD="
set "PYWCMD="
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import numpy, PIL" >nul 2>nul
  if not errorlevel 1 (
    set "PYCMD=.venv\Scripts\python.exe"
    set "PYWCMD=.venv\Scripts\pythonw.exe"
  )
)
if not defined PYCMD (
  py -3 -c "import numpy, PIL" >nul 2>nul
  if not errorlevel 1 (
    set "PYCMD=py -3"
    set "PYWCMD=pyw -3"
  )
)
if not defined PYCMD (
  python -c "import numpy, PIL" >nul 2>nul
  if not errorlevel 1 (
    set "PYCMD=python"
    set "PYWCMD=pythonw"
  )
)
if not defined PYCMD (
  echo Python 3 + numpy + Pillow was not found.
  echo Install them with:  python -m pip install Pillow numpy
  pause
  exit /b 1
)

rem 背景啟動（pythonw，沒有 console 視窗）。網址會寫進 webui_url.txt 並自動開分頁。
rem 之後要停止控制台：用網頁右上角的「結束控制台」按鈕。
rem 雙擊 GBF控制台.vbs 可以連這個 cmd 視窗都不出現。
start "" %PYWCMD% "gbf_webui.py" %*
exit /b 0
