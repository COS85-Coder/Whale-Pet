@echo off
REM ============================================================
REM  私有 Live2D 模型加密备份（发布封存用）
REM  源目录：D:\deepseek-harness\pet-models-private
REM  产物：  D:\deepseek-harness\鲸娘模型_加密备份_日期.7z
REM  密码：  运行时手输，不会写进脚本、不会留在日志里
REM ============================================================
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo 没找到 python，请先装 Python 3.10+ 并加入 PATH
  pause
  exit /b 1
)

python -c "import py7zr" >nul 2>nul
if errorlevel 1 (
  echo 正在安装 py7zr ...
  python -m pip install py7zr
)

if "%~1"=="" (
  python backup_models.py
) else (
  python backup_models.py --out "%~1"
)

echo.
pause
