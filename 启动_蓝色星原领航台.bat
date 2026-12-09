@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if exist "蓝色星原领航台.exe" (
  start "" "蓝色星原领航台.exe" %*
  exit /b
)
if exist "dist\蓝色星原领航台\蓝色星原领航台.exe" (
  start "" "dist\蓝色星原领航台\蓝色星原领航台.exe" %*
  exit /b
)
where pyw.exe >nul 2>&1
if not errorlevel 1 (
  start "" pyw.exe -3.12 "%~dp0run_overlay.py" %*
  exit /b
)
where pythonw.exe >nul 2>&1
if not errorlevel 1 (
  start "" pythonw.exe "%~dp0run_overlay.py" %*
  exit /b
)
echo 请解压完整发布包，或安装 Python 3.12 及发布说明中列出的依赖。
pause
exit /b 1
