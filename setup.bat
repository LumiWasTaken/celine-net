@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo.
echo === celine-net setup ===
echo.

where docker >nul 2>nul
if errorlevel 1 (
    echo Docker was not found on PATH.
    echo Install Docker Desktop from https://www.docker.com/products/docker-desktop/ and run setup.bat again.
    pause
    exit /b 1
)

docker info >nul 2>nul
if errorlevel 1 (
    echo Docker is installed, but the Docker daemon is not running.
    echo Start Docker Desktop, wait until it is ready, and run setup.bat again.
    pause
    exit /b 1
)

docker compose version >nul 2>nul
if errorlevel 1 (
    echo Docker Compose v2 was not found. Update Docker Desktop and try again.
    pause
    exit /b 1
)

set "WRITE_ENV=Y"
if exist ".env" (
    echo Found an existing .env file in this folder.
    set /p "WRITE_ENV=Overwrite .env with new choices? [y/N]: "
    if /i not "!WRITE_ENV!"=="y" if /i not "!WRITE_ENV!"=="yes" (
        set "WRITE_ENV=N"
    ) else (
        set "WRITE_ENV=Y"
    )
)

set "LOGIN_MODE=on"
if "!WRITE_ENV!"=="Y" (
    echo.
    echo Pick which optional services to run alongside the app. Press Enter for the default.
    echo.

    set "PROFILES="

    set "ANS=Y"
    set /p "ANS=Web search via private SearXNG? [Y/n]: "
    if /i not "!ANS!"=="n" if /i not "!ANS!"=="no" (
        set "PROFILES=!PROFILES!,web"
    )

    set "ANS=N"
    set /p "ANS=Linux computer for the agent (shellbox)? [y/N]: "
    if /i "!ANS!"=="y" set "USE_SHELLBOX=Y"
    if /i "!ANS!"=="yes" set "USE_SHELLBOX=Y"
    if "!USE_SHELLBOX!"=="Y" (
        set "PROFILES=!PROFILES!,shellbox"
        set "ANS=N"
        set /p "ANS=  Daily morning reset of the Linux box (mounts Docker socket)? [y/N]: "
        if /i "!ANS!"=="y" set "PROFILES=!PROFILES!,shellbox-reset"
        if /i "!ANS!"=="yes" set "PROFILES=!PROFILES!,shellbox-reset"
    )

    set "ANS=N"
    set /p "ANS=Brave browser for the agent (browser)? [y/N]: "
    if /i "!ANS!"=="y" set "PROFILES=!PROFILES!,browser"
    if /i "!ANS!"=="yes" set "PROFILES=!PROFILES!,browser"

    set "ANS=N"
    set /p "ANS=Discord archive connector (discord)? [y/N]: "
    if /i "!ANS!"=="y" set "PROFILES=!PROFILES!,discord"
    if /i "!ANS!"=="yes" set "PROFILES=!PROFILES!,discord"

    set "ANS=N"
    set /p "ANS=WhatsApp archive connector (whatsapp)? [y/N]: "
    if /i "!ANS!"=="y" set "PROFILES=!PROFILES!,whatsapp"
    if /i "!ANS!"=="yes" set "PROFILES=!PROFILES!,whatsapp"

    if defined PROFILES set "PROFILES=!PROFILES:~1!"

    echo.
    set "ANS=Y"
    set /p "ANS=Require login on localhost? (say n for local-only single user) [Y/n]: "
    if /i "!ANS!"=="n" set "LOGIN_MODE=off"
    if /i "!ANS!"=="no" set "LOGIN_MODE=off"

    set "TZ_VAL=UTC"
    set /p "TZ_VAL=Time zone (IANA name, e.g. America/New_York, Europe/Berlin) [UTC]: "
    if "!TZ_VAL!"=="" set "TZ_VAL=UTC"

    (
        echo # Written by setup.bat
        echo COMPOSE_PROFILES=!PROFILES!
        echo CELINE_IMAGES=ghcr.io/lumiwastaken/celine-net
        echo CELINE_TAG=latest
        echo CELINE_PUBLISH=127.0.0.1:8766
        echo CELINE_LOGIN=!LOGIN_MODE!
        echo TZ=!TZ_VAL!
    ) > .env

    echo.
    echo Wrote .env (COMPOSE_PROFILES=!PROFILES!, CELINE_LOGIN=!LOGIN_MODE!, TZ=!TZ_VAL!^).
)

echo.
echo Pulling latest images from ghcr.io...
docker compose pull
if errorlevel 1 (
    echo Failed to pull images. Check your internet connection and try again.
    pause
    exit /b 1
)

echo.
echo Starting celine-net...
docker compose up -d
if errorlevel 1 (
    echo Failed to start containers. Run "docker compose logs" for details.
    pause
    exit /b 1
)

echo.
echo Waiting for celine to become healthy...
set "READY=0"
for /l %%i in (1,1,45) do (
    if "!READY!"=="0" (
        docker compose ps --status healthy --services 2>nul | findstr /x "celine" >nul 2>nul
        if not errorlevel 1 (
            set "READY=1"
        ) else (
            timeout /t 2 /nobreak >nul
        )
    )
)

echo.
echo celine-net is running at: http://localhost:8766
echo.
if /i "!LOGIN_MODE!"=="on" (
    for /f "usebackq delims=" %%c in (`docker compose exec -T -u celine celine cat /data/app/setup-code.txt 2^>nul`) do (
        echo First-run setup code: %%c
        echo.
    )
)
echo Local model server tip: use http://host.docker.internal:^<port^> in Settings, Models.
echo To stop later: docker compose down
echo.

start "" "http://localhost:8766"
pause
