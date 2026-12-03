@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem 本机模式：服务直接运行在 Windows 上，可浏览本机磁盘（像软件版一样选目录）
set DATA_DIR=%~dp0data
set WORK_DIR=%~dp0work
set PROJECTS_ROOT=%~dp0projects
if not exist "%DATA_DIR%" mkdir "%DATA_DIR%"
if not exist "%WORK_DIR%" mkdir "%WORK_DIR%"
if not exist "%PROJECTS_ROOT%" mkdir "%PROJECTS_ROOT%"

set PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe
if not exist "%PY%" set PY=python

"%PY%" -c "import flask,waitress,paramiko" 2>nul
if errorlevel 1 (
  echo Installing dependencies...
  "%PY%" -m pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
)

echo.
echo Blog Deploy Web UI
echo Open: http://127.0.0.1:8080
echo Keep this window open. Press Ctrl+C to stop.
echo.
start "" http://127.0.0.1:8080
"%PY%" app.py
pause
