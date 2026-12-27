@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
title celine-net Launcher ^& Setup

set "ALL_PROFILES=--profile web --profile shellbox --profile shellbox-reset --profile browser --profile discord --profile whatsapp --profile reranker"
set "CLI_CMD=%~1"

echo.
echo ========================================================
echo   celine-net Setup, Launcher ^& Updater
echo ========================================================
echo.

:: ---- 1. Check Docker installation & PATH ------------------------------------
where docker >nul 2>nul
if not errorlevel 1 goto :check_daemon

if exist "%ProgramFiles%\Docker\Docker\resources\bin\docker.exe" (
    set "PATH=%ProgramFiles%\Docker\Docker\resources\bin;%PATH%"
    goto :check_daemon
)
if exist "%LocalAppData%\Programs\Docker\Docker\resources\bin\docker.exe" (
    set "PATH=%LocalAppData%\Programs\Docker\Docker\resources\bin;%PATH%"
    goto :check_daemon
)

echo [!] Docker was not found on this PC.
echo     celine-net runs inside Docker Desktop (Windows WSL2 Linux containers).
echo.
echo   [1] Install Docker Desktop automatically via winget
echo   [2] Open the Docker Desktop download page in your browser
echo   [Q] Quit
echo.
set "DK_CHOICE=2"
set /p "DK_CHOICE=Choose [1/2/Q] (default 2): "
if /i "%DK_CHOICE%"=="q" exit /b 1
if "%DK_CHOICE%"=="1" goto :winget_docker
start "" "https://www.docker.com/products/docker-desktop/"
echo.
echo Install Docker Desktop, start it once, and run setup.bat again.
pause
exit /b 1

:winget_docker
where winget >nul 2>nul
if errorlevel 1 (
    echo winget is not available. Opening the download page instead...
    start "" "https://www.docker.com/products/docker-desktop/"
    pause
    exit /b 1
)
echo Installing Docker Desktop via winget...
winget install -e --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements
echo.
echo Once Docker Desktop finishes installing (a reboot or sign-out may be required),
echo start Docker Desktop and run setup.bat again.
pause
exit /b 0

:: ---- 2. Ensure Docker daemon is running -------------------------------------
:check_daemon
docker info >nul 2>nul
if not errorlevel 1 goto :check_os_type

set "DD_EXE="
if exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" set "DD_EXE=%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
if not defined DD_EXE if exist "%LocalAppData%\Programs\Docker\Docker\Docker Desktop.exe" set "DD_EXE=%LocalAppData%\Programs\Docker\Docker\Docker Desktop.exe"

if not defined DD_EXE (
    echo [!] Docker is installed, but the Docker daemon is not running.
    echo     Start Docker Desktop, wait until it says "Engine running", and run setup.bat again.
    pause
    exit /b 1
)

echo Docker Desktop is not running yet. Starting Docker Desktop for you...
start "" "%DD_EXE%"
echo Waiting up to 2 minutes for the Docker engine to finish starting...
set /a WAIT_TRIES=0
:wait_daemon_loop
set /a WAIT_TRIES+=1
if %WAIT_TRIES% gtr 60 (
    echo.
    echo [!] Docker Desktop is still not ready after 2 minutes.
    echo     Check the Docker Desktop window for any WSL2 or first-run prompts, then run setup.bat again.
    pause
    exit /b 1
)
timeout /t 2 /nobreak >nul
docker info >nul 2>nul
if errorlevel 1 goto :wait_daemon_loop
echo Docker engine is ready.

:: ---- 3. Ensure Linux containers & Engine >= 26 & Compose v2 -----------------
:check_os_type
set "DK_OS="
for /f "usebackq delims=" %%o in (`docker info --format "{{.OSType}}" 2^>nul`) do set "DK_OS=%%o"
if /i "%DK_OS%"=="linux" goto :check_version

echo.
echo [!] Docker Desktop is currently set to "%DK_OS%" containers instead of "linux" containers.
echo     Right-click the Docker whale icon in the Windows system tray (bottom right)
echo     and click "Switch to Linux containers...".
echo.
set "RETRY_OS=Y"
set /p "RETRY_OS=Press Enter once switched to re-check (or Q to quit): "
if /i "%RETRY_OS%"=="q" exit /b 1
goto :check_os_type

:check_version
set "DK_VER="
for /f "usebackq tokens=1 delims=." %%v in (`docker version --format "{{.Server.Version}}" 2^>nul`) do set "DK_VER=%%v"
if defined DK_VER (
    if %DK_VER% lss 26 (
        echo [!] Your Docker Engine version is %DK_VER% ^(needs Docker Engine 26 or newer^).
        echo     Open Docker Desktop -^> Check for updates, update it, and run setup.bat again.
        pause
        exit /b 1
    )
)

docker compose version >nul 2>nul
if errorlevel 1 (
    echo [!] "docker compose" ^(Compose v2^) was not found. Update Docker Desktop and try again.
    pause
    exit /b 1
)

:: ---- 4. Load current .env if present & route command or menu ----------------
call :load_env

if /i "%CLI_CMD%"=="_post_pull" goto :pull_and_start
if /i "%CLI_CMD%"=="update" goto :do_update_and_start
if /i "%CLI_CMD%"=="start" goto :do_start_only
if /i "%CLI_CMD%"=="stop" goto :do_stop
if /i "%CLI_CMD%"=="logs" goto :do_logs
if /i "%CLI_CMD%"=="reset" goto :do_reset
if /i "%CLI_CMD%"=="reconfigure" goto :wizard

if not exist ".env" goto :wizard

:menu
call :load_env
echo.
echo Current configuration (.env):
echo   URL:      http://localhost:%APP_PORT%
echo   Login:    %LOGIN_MODE%
if defined CUR_PROFILES (
    echo   Add-ons:  %CUR_PROFILES%
) else (
    echo   Add-ons:  none ^(core app only^)
)
echo.
echo What would you like to do?
echo   [1] Start / Update  ^(update git repo + pull latest Docker images + start^)
echo   [2] Change features, port, or login settings
echo   [3] Stop celine-net
echo   [4] View status, recent logs ^& first-run setup code
echo   [5] Start fresh     ^(wipe all data, chats ^& settings and set up from scratch^)
echo   [Q] Quit
echo.
set "CHOICE=1"
set /p "CHOICE=Select [1-5 or Q] (Enter = 1): "
if "%CHOICE%"=="1" goto :do_update_and_start
if "%CHOICE%"=="2" goto :wizard
if "%CHOICE%"=="3" goto :do_stop
if "%CHOICE%"=="4" goto :do_logs
if "%CHOICE%"=="5" goto :do_reset
if /i "%CHOICE%"=="q" exit /b 0
echo Invalid choice.
goto :menu

:: ---- 5. Interactive Setup Wizard --------------------------------------------
:wizard
echo.
echo --- Configure celine-net ---
echo Press Enter on any question to accept the default in brackets.
echo.

set "NEW_PROFILES="

call :ask_yn USE_WEB "Enable web search via private SearXNG? [Y/n]:" Y
if "%USE_WEB%"=="Y" set "NEW_PROFILES=%NEW_PROFILES%,web"

call :ask_yn USE_SB "Enable Linux computer for the agent (shellbox)? [y/N]:" N
if "%USE_SB%"=="N" goto :after_sb
set "NEW_PROFILES=%NEW_PROFILES%,shellbox"
call :ask_yn USE_SBR "  Enable daily 4am reset of the Linux box (mounts Docker socket)? [y/N]:" N
if "%USE_SBR%"=="Y" set "NEW_PROFILES=%NEW_PROFILES%,shellbox-reset"
:after_sb

call :ask_yn USE_BR "Enable Brave browser for the agent (browser)? [y/N]:" N
if "%USE_BR%"=="Y" set "NEW_PROFILES=%NEW_PROFILES%,browser"

call :ask_yn USE_DC "Enable Discord archive connector (discord)? [y/N]:" N
if "%USE_DC%"=="Y" set "NEW_PROFILES=%NEW_PROFILES%,discord"

call :ask_yn USE_WA "Enable WhatsApp archive connector (whatsapp)? [y/N]:" N
if "%USE_WA%"=="Y" set "NEW_PROFILES=%NEW_PROFILES%,whatsapp"

if defined NEW_PROFILES set "NEW_PROFILES=%NEW_PROFILES:~1%"

echo.
call :ask_yn REQ_LOGIN "Require login on localhost? (answer n to skip login on this PC) [Y/n]:" Y
set "LOGIN_MODE=on"
if "%REQ_LOGIN%"=="N" set "LOGIN_MODE=off"

:: Port check (finds default or existing port, checks if free when celine isn't already holding it)
set "DEF_PORT=%APP_PORT%"
if not defined DEF_PORT set "DEF_PORT=8766"
docker compose ps --services --status running 2>nul | findstr /x "celine" >nul 2>nul
if errorlevel 1 call :ensure_free_port DEF_PORT
set "CHOSEN_PORT=%DEF_PORT%"
set /p "CHOSEN_PORT=Local port for the web UI [%DEF_PORT%]: "
call :sanitize_port CHOSEN_PORT "%DEF_PORT%"
set "APP_PORT=%CHOSEN_PORT%"

:: Auto-detect Windows -> IANA timezone via PowerShell (.NET), fallback to UTC
set "DEF_TZ=%TZ_VAL%"
if not defined DEF_TZ call :detect_tz DEF_TZ
set "CHOSEN_TZ=%DEF_TZ%"
set /p "CHOSEN_TZ=Time zone [%DEF_TZ%]: "
if not defined CHOSEN_TZ set "CHOSEN_TZ=%DEF_TZ%"
set "TZ_VAL=%CHOSEN_TZ%"

(
    echo # Generated by setup.bat
    echo COMPOSE_PROFILES=%NEW_PROFILES%
    echo CELINE_IMAGES=ghcr.io/lumiwastaken/celine-net
    echo CELINE_TAG=latest
    echo CELINE_PUBLISH=127.0.0.1:%APP_PORT%
    echo CELINE_LOGIN=%LOGIN_MODE%
    echo TZ=%TZ_VAL%
) > ".env"

echo.
echo Saved .env ^(port %APP_PORT%, login %LOGIN_MODE%, time zone %TZ_VAL%^).

:: Stop any previously running profile containers cleanly before starting new set
docker compose %ALL_PROFILES% down --remove-orphans >nul 2>nul
goto :pull_and_start

:: ---- 6. Repo Updater + Image Updater + Start --------------------------------
:do_update_and_start
call :update_repo

:pull_and_start
call :load_env
echo.
echo Pulling latest Docker images from ghcr.io...
docker compose pull
if errorlevel 1 (
    echo.
    echo [!] Failed to pull images. Check your internet connection and try again.
    if "%CLI_CMD%"=="" pause
    exit /b 1
)

:do_start_only
call :load_env
echo.
echo Starting celine-net containers...
docker compose up -d --remove-orphans
if errorlevel 1 (
    echo.
    echo [!] Failed to start containers ^(port %APP_PORT% may be in use or reserved by Windows^).
    echo     Re-run setup.bat and choose option [2] to pick a different port.
    echo.
    docker compose logs --tail 25
    if "%CLI_CMD%"=="" pause
    exit /b 1
)

echo Waiting for celine to become healthy...
set /a H_TRIES=0
:health_loop
docker compose ps --status healthy --services 2>nul | findstr /x "celine" >nul 2>nul
if not errorlevel 1 goto :healthy_ok
set /a H_TRIES+=1
if %H_TRIES% geq 45 goto :healthy_timeout
timeout /t 2 /nobreak >nul
goto :health_loop

:healthy_timeout
echo.
echo [!] celine did not report healthy within 90 seconds. Recent container logs:
echo --------------------------------------------------------
docker compose logs --tail 40 celine
echo --------------------------------------------------------
if "%CLI_CMD%"=="" pause
exit /b 1

:healthy_ok
echo.
echo ========================================================
echo   celine-net is running at: http://localhost:%APP_PORT%
echo ========================================================
echo.
if /i "%LOGIN_MODE%"=="on" call :print_setup_code
echo Tip for local LLMs ^(LM Studio, llama.cpp, Ollama, koboldcpp^):
echo   Use http://host.docker.internal:^<port^> as the Address in Settings -^> Models.
echo.
echo Run setup.bat anytime to update, change features, stop, or reset.
echo.
start "" "http://localhost:%APP_PORT%"
if "%CLI_CMD%"=="" pause
exit /b 0

:: ---- 7. Stop / Logs / Factory Reset -----------------------------------------
:do_stop
echo.
echo Stopping all celine-net containers ^(your data stays intact^)...
docker compose %ALL_PROFILES% down --remove-orphans
echo Stopped.
if "%CLI_CMD%"=="" pause
exit /b 0

:do_logs
call :load_env
echo.
echo --- Running containers ---
docker compose %ALL_PROFILES% ps
echo.
if /i "%LOGIN_MODE%"=="on" call :print_setup_code
echo --- Last 40 log lines (celine) ---
docker compose logs --tail 40 celine
echo.
if "%CLI_CMD%"=="" pause
goto :menu

:do_reset
echo.
echo ========================================================
echo   WARNING: FACTORY RESET
echo ========================================================
echo This will permanently delete ALL celine-net Docker volumes:
echo   - All chats, memories/notebook, and documents
echo   - All saved settings, API keys, and passkeys/passwords
echo   - Linked WhatsApp / Discord sessions and shellbox files
echo.
set "CONFIRM_RESET="
set /p "CONFIRM_RESET=Type RESET in ALL CAPS to wipe everything (or press Enter to cancel): "
if not "%CONFIRM_RESET%"=="RESET" (
    echo Reset cancelled. Nothing was deleted.
    if "%CLI_CMD%"=="" pause
    goto :menu
)
echo.
echo Stopping containers and deleting volumes...
docker compose %ALL_PROFILES% down -v --remove-orphans
if exist ".env" del /f /q ".env"
echo Everything wiped cleanly. Starting fresh setup...
set "APP_PORT=8766"
set "TZ_VAL="
goto :wizard

:: =============================================================================
:: Subroutines
:: =============================================================================

:ask_yn
:: %1 = out var, %2 = prompt string, %3 = default (Y or N)
set "_RAW="
set /p "_RAW=%~2 "
if not defined _RAW set "_RAW=%~3"
set "_CH=%_RAW:~0,1%"
if /i "%_CH%"=="y" (
    set "%~1=Y"
) else if /i "%_CH%"=="n" (
    set "%~1=N"
) else (
    set "%~1=%~3"
)
exit /b 0

:load_env
set "CUR_PROFILES="
set "LOGIN_MODE=on"
set "PUBLISH_RAW=127.0.0.1:8766"
set "APP_PORT=8766"
set "TZ_VAL="
if not exist ".env" exit /b 0
for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
    if /i "%%a"=="COMPOSE_PROFILES" set "CUR_PROFILES=%%b"
    if /i "%%a"=="CELINE_LOGIN" if not "%%b"=="" set "LOGIN_MODE=%%b"
    if /i "%%a"=="CELINE_PUBLISH" if not "%%b"=="" set "PUBLISH_RAW=%%b"
    if /i "%%a"=="TZ" if not "%%b"=="" set "TZ_VAL=%%b"
)
for /f "tokens=1,2 delims=:" %%x in ("%PUBLISH_RAW%") do (
    if "%%y"=="" (
        set "APP_PORT=%%x"
    ) else (
        set "APP_PORT=%%y"
    )
)
exit /b 0

:sanitize_port
set "_P=%~2"
for /f "delims=0123456789" %%x in ("%CHOSEN_PORT%") do set "CHOSEN_PORT="
if defined CHOSEN_PORT set "_P=%CHOSEN_PORT%"
set "%~1=%_P%"
exit /b 0

:ensure_free_port
where powershell >nul 2>nul
if errorlevel 1 exit /b 0
set "_FREE="
for /f "usebackq delims=" %%p in (`powershell -NoProfile -Command "$p = %DEF_PORT%; while ($p -lt 8899) { try { $l = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $p); $l.Start(); $l.Stop(); Write-Output $p; break } catch { $p++ } }" 2^>nul`) do set "_FREE=%%p"
if defined _FREE (
    if not "%_FREE%"=="%DEF_PORT%" (
        echo [i] Port %DEF_PORT% is busy or reserved by Windows; suggesting free port %_FREE%.
        set "%~1=%_FREE%"
    )
)
exit /b 0

:detect_tz
set "_TZ=UTC"
where powershell >nul 2>nul
if errorlevel 1 (
    set "%~1=UTC"
    exit /b 0
)
for /f "usebackq delims=" %%t in (`powershell -NoProfile -Command "$i=''; if ([System.TimeZoneInfo]::TryConvertWindowsIdToIanaId([System.TimeZoneInfo]::Local.Id, [ref]$i) -and $i) { Write-Output $i } else { Write-Output 'UTC' }" 2^>nul`) do set "_TZ=%%t"
set "%~1=%_TZ%"
exit /b 0

:print_setup_code
set "SETUP_CODE="
for /f "usebackq delims=" %%c in (`docker compose exec -T -u celine celine cat /data/app/setup-code.txt 2^>nul`) do set "SETUP_CODE=%%c"
if not defined SETUP_CODE exit /b 0
echo First-run setup code: %SETUP_CODE%
where clip >nul 2>nul
if not errorlevel 1 (
    <nul set /p "=%SETUP_CODE%" | clip 2>nul
    echo ^(Copied to your clipboard - just press Ctrl+V on the setup page!^)
)
echo.
exit /b 0

:update_repo
if not exist ".git" exit /b 0
where git >nul 2>nul
if errorlevel 1 exit /b 0
echo.
echo Checking GitHub for repository updates...
git fetch origin master --quiet 2>nul
if errorlevel 1 (
    echo [i] Could not reach GitHub for git updates; continuing with local files.
    exit /b 0
)
set "LOCAL_SHA="
set "REMOTE_SHA="
for /f "usebackq delims=" %%h in (`git rev-parse HEAD 2^>nul`) do set "LOCAL_SHA=%%h"
for /f "usebackq delims=" %%h in (`git rev-parse origin/master 2^>nul`) do set "REMOTE_SHA=%%h"
if "%LOCAL_SHA%"=="%REMOTE_SHA%" (
    echo Repository files are already up to date.
    exit /b 0
)
git diff --quiet 2>nul
if errorlevel 1 goto :repo_dirty
git diff --cached --quiet 2>nul
if errorlevel 1 goto :repo_dirty

echo Updating repository files from origin/master...
git pull --ff-only origin master && ( "%~f0" _post_pull & exit )
exit /b 0

:repo_dirty
echo.
echo [!] Local changes to repository files were detected:
git status -s -uno
echo.
echo Your .env file and Docker data are NOT affected by resetting repo files.
call :ask_yn DO_CLEAN_PULL "Discard local repo file edits and update cleanly from GitHub? [y/N]:" N
if "%DO_CLEAN_PULL%"=="Y" (
    git reset --hard origin/master && ( echo Repository updated to latest origin/master. & "%~f0" _post_pull & exit )
) else (
    echo Keeping your local file edits and continuing.
)
exit /b 0
