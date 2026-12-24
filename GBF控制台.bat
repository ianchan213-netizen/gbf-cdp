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
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import numpy, PIL" >nul 2>nul
  if not errorlevel 1 set "PYCMD=.venv\Scripts\python.exe"
)
if not defined PYCMD (
  py -3 -c "import numpy, PIL" >nul 2>nul
  if not errorlevel 1 set "PYCMD=py -3"
)
if not defined PYCMD (
  python -c "import numpy, PIL" >nul 2>nul
  if not errorlevel 1 set "PYCMD=python"
)
if not defined PYCMD (
  echo Python 3 + numpy + Pillow was not found.
  echo Install them with:  python -m pip install Pillow numpy
  pause
  exit /b 1
)

echo ================================================================
echo  GBF 控制台：在瀏覽器裡開關、看即時狀態與日誌
echo.
echo  這個視窗是伺服器，關掉它就等於關掉控制台
echo  停止自動刷本請按控制台裡的「安全停止」（或直接關這個視窗）
echo  注意：不要與舊版 GBF自動刷本.bat 同時開啟
echo  Chrome 視窗可以放到後面，但不要最小化
echo ================================================================
echo.

%PYCMD% "gbf_webui.py" %*
echo.
pause
