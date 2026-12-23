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

rem 逐個候選 interpreter 試，揀第一個真係有 numpy + PIL 嘅
rem （本機實測：py -3 會揀到 Python 3.15，嗰個冇裝 numpy；python 係 3.12 有裝）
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
echo  GBF CDP 版：唔會郁你嘅滑鼠、唔會搶 foreground
echo.
echo  停止：喺呢個窗按 Ctrl+C，或者直接閂咗個窗
echo  注意：唔好同舊版 GBF自動刷本.bat 同時開
echo  Chrome 窗可以擺後面，但唔好最小化
echo ================================================================
echo.

%PYCMD% "gbf_cdp.py" %*
echo.
pause
