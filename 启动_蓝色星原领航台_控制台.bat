@echo off
chcp 65001 >nul
cd /d "%~dp0"
"%LocalAppData%\Programs\Python\Python312\python.exe" -X utf8 "%~dp0run_overlay.py" %*
if errorlevel 1 pause
