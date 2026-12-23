@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" python -m venv .venv || goto failed
".venv\Scripts\python.exe" -c "import certifi, flask, pycurl, waitress, ijson, mcp.server.fastmcp" >nul 2>&1
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto failed
)
".venv\Scripts\python.exe" app.py --open %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo Gagal menjalankan Proxy Tools. Periksa pesan di atas.
pause
exit /b 1
