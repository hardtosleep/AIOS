@echo off
REM ============================================================
REM  Push this repo to github.com:hardtosleep/AIOS.git over SSH.
REM  HTTPS port 443 is blocked by the local gateway; SSH (22) works.
REM
REM  ONE-TIME SETUP REQUIRED (do this on github.com in a browser):
REM    1) Create an EMPTY repository named "AIOS" (no README, no license)
REM    2) Settings -> SSH and GPG keys -> New SSH key -> paste the PUBLIC key
REM       from D:\AIOS-ssh\id_ed25519_aios.pub
REM  Then just double-click this file.
REM ============================================================
setlocal
set "ROOT=%~dp0"
set "KEY=D:/AIOS-ssh/id_ed25519_aios"
set "PUBKEY=D:/AIOS-ssh/id_ed25519_aios.pub"
set "KH=D:/AIOS-ssh/known_hosts"
cd /d "%ROOT%"

echo === Push AIOS course repo over SSH ===
echo.

if not exist "D:\AIOS-ssh\id_ed25519_aios" goto :nokey
if not exist ".git" goto :nogit

echo Public key (add this to GitHub if you have not yet):
type "%PUBKEY%"
echo.

git remote set-url origin git@github.com:hardtosleep/AIOS.git
set "GIT_SSH_COMMAND=ssh -i %KEY% -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=%KH% -o ConnectTimeout=15"

git push -u origin main
if errorlevel 1 goto :failed

echo.
echo [OK] Pushed to https://github.com/hardtosleep/AIOS
echo      Remote is now SSH. Teammates can still clone with the HTTPS URL.
echo.
pause
exit /b 0

:failed
echo.
echo [FAILED] Check these three things:
echo   1) Repository https://github.com/hardtosleep/AIOS exists and is EMPTY
echo   2) The PUBLIC key above is added to your GitHub account
echo   3) If the remote already has commits, run: git pull --rebase origin main
echo.
pause
exit /b 1

:nokey
echo [ERROR] SSH key not found at D:\AIOS-ssh\id_ed25519_aios
echo         Ask the repo owner for the key, or generate a new pair.
pause
exit /b 1

:nogit
echo [ERROR] No .git here. Run this file from the repository root.
pause
exit /b 1
