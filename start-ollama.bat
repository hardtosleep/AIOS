@echo off
REM ============================================================
REM  AIOS course project - start Ollama server
REM  Works wherever this repo is cloned. Keep this window open.
REM  Uses .\ollama\ollama.exe if present, otherwise "ollama" from PATH.
REM ============================================================
setlocal
set "ROOT=%~dp0"
set "OLLAMA_MODELS=%ROOT%ollama-models"
set "OLLAMA_HOST=127.0.0.1:11434"
set "NO_PROXY=localhost,127.0.0.1,::1"
set "no_proxy=localhost,127.0.0.1,::1"

set "EXE=%ROOT%ollama\ollama.exe"
if exist "%EXE%" goto :found
set "EXE=ollama"
where ollama >nul 2>nul
if not errorlevel 1 goto :found

echo [ERROR] Ollama not found. Install it from https://ollama.com/download
echo         or unzip the portable build into .\ollama\
pause
exit /b 1

:found
echo Ollama server starting on %OLLAMA_HOST%
echo Models directory: %OLLAMA_MODELS%
echo First time here? Run: ollama pull qwen3:1.7b
echo Keep this window open. Press Ctrl+C to stop.
echo.
"%EXE%" serve
