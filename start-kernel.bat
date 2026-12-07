@echo off
REM ============================================================
REM  AIOS course project - start the AIOS kernel
REM  Prerequisite: start-ollama.bat must be running in another window
REM  Works wherever this repo is cloned.
REM ============================================================
setlocal
set "ROOT=%~dp0"
set "PY=%ROOT%venv\Scripts\python.exe"
set "NO_PROXY=localhost,127.0.0.1,::1"
set "no_proxy=localhost,127.0.0.1,::1"
REM Avoid blocked outbound fetches at import time (raw.githubusercontent.com / HF hub)
set "LITELLM_LOCAL_MODEL_COST_MAP=True"
set "HF_HUB_OFFLINE=1"
set "TRANSFORMERS_OFFLINE=1"
set "ANONYMIZED_TELEMETRY=False"
REM Windows GBK console cannot print emoji in kernel logs; force UTF-8 IO
set "PYTHONIOENCODING=utf-8"

if not exist "%PY%" goto :novenv
cd /d "%ROOT%AIOS"
echo AIOS kernel starting on http://127.0.0.1:8000
echo Docs: http://127.0.0.1:8000/docs
echo Keep this window open. Press Ctrl+C to stop.
echo.
"%PY%" -m uvicorn runtime.launch:app --host 127.0.0.1 --port 8000
goto :eof

:novenv
echo [ERROR] No virtual environment found at:
echo   %PY%
echo Run the install steps in README.md first (create venv, then uv pip install).
pause
exit /b 1
