@echo off
chcp 65001 >nul
title GBF 自動刷本 (CDP 版)
cd /d "%~dp0"

for %%F in ("gbf_cdp.py" "cdp.py" "ref_turn1.png") do (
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
echo  GBF CDP 版：不會移動你的滑鼠、不會搶 foreground
echo.
echo  停止：在這個視窗按 Ctrl+C，或者直接關閉這個視窗
echo  注意：不要與舊版 GBF自動刷本.bat 同時開啟
echo  Chrome 視窗可以放到後面，但不要最小化
echo ================================================================
echo.

%PYCMD% "gbf_cdp.py" %*
echo.
pause
