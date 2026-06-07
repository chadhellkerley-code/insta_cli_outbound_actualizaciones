@echo off
setlocal EnableExtensions EnableDelayedExpansion

call :main
set "EXIT_CODE=%ERRORLEVEL%"
endlocal & exit /b %EXIT_CODE%

:main
title Insta CLI Outbound - Agente
echo ================================
echo   Insta CLI Outbound
echo ================================
echo.

set "BASE=%USERPROFILE%\InstaCliOutbound"
if not defined GITHUB_TOKEN set "GITHUB_TOKEN="
set "TOKEN=%GITHUB_TOKEN%"
set "PRIVATE_REPO=chadhellkerley-code/insta_cli_outbound"
set "PUBLIC_REPO=chadhellkerley-code/insta_cli_outbound_actualizaciones"
set "PUBLIC_START_URL=https://raw.githubusercontent.com/chadhellkerley-code/insta_cli_outbound_actualizaciones/main/start.bat"
set "PYTHON_INSTALLER_URL=https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe"
set "MKCERT_URL=https://github.com/FiloSottile/mkcert/releases/download/v1.4.4/mkcert-v1.4.4-windows-amd64.exe"
if not defined PANEL_URL set "PANEL_URL=https://insta-cli-outbound.vercel.app"
if not defined PANEL_ORIGIN set "PANEL_ORIGIN=https://insta-cli-outbound.vercel.app"
if not defined AUTO_OPEN_PANEL set "AUTO_OPEN_PANEL=0"
set "VERSION_FILE=%BASE%\version.txt"
set "CURRENT_VERSION=1.0.0"
set "AGENT_MAIN_FILE=%BASE%\agent\main.py"
set "AGENT_LAUNCHER_FILE=%BASE%\agent\launcher.py"
set "AGENT_ENV_FILE=%BASE%\agent\.env"
set "REQUIREMENTS_FILE=%BASE%\worker\requirements.txt"
set "WORKER_METADATA_STORE_FILE=%BASE%\worker\metadata_store.py"
set "WORKER_DATABASE_FILE=%BASE%\worker\database.py"
set "REQUIREMENTS_STAMP=%BASE%\runtime\requirements.sha256"
set "PYTHON_EXE="
set "CHROME_EXE="

if not exist "%BASE%" mkdir "%BASE%" || goto :fail
call :ensure_directories || goto :fail

if exist "%VERSION_FILE%" set /p CURRENT_VERSION=<"%VERSION_FILE%"
echo Version actual: %CURRENT_VERSION%

call :ensure_python || goto :fail
call :check_for_updates || goto :fail
if defined RESTART_TRIGGERED exit /b 0

call :ensure_code_present || goto :fail
call :sync_requirements || goto :fail
call :ensure_mkcert || goto :fail
call :ensure_certificates || goto :fail
call :preflight_agent || goto :fail

echo.
echo Iniciando agente local...
echo.
set "INSTA_CLI_BASE=%BASE%"
if not defined LOCAL_AGENT_ALLOWED_ORIGINS set "LOCAL_AGENT_ALLOWED_ORIGINS=%PANEL_ORIGIN%"
if /i "%AUTO_OPEN_PANEL%"=="1" call :open_panel
cd /d "%BASE%"
"%PYTHON_EXE%" -m agent.launcher --base-dir "%BASE%" --port 43125
set "UVICORN_EXIT=%ERRORLEVEL%"
if not "%UVICORN_EXIT%"=="0" (
    echo.
    echo El agente se cerro con error.
)
pause
exit /b %UVICORN_EXIT%

:fail
echo.
echo No se pudo iniciar Insta CLI Outbound.
echo Si el problema persiste, volve a ejecutar setup.bat.
pause
exit /b 1

:ensure_directories
for %%D in (runtime browsers profiles cookies data logs cache shared dms) do (
    if not exist "%BASE%\%%D" mkdir "%BASE%\%%D" || exit /b 1
)
exit /b 0

:resolve_python
set "PYTHON_EXE="
for %%P in (
    "%ProgramFiles%\Python311\python.exe"
    "%ProgramFiles%\Python312\python.exe"
    "%LocalAppData%\Programs\Python\Python311\python.exe"
    "%LocalAppData%\Programs\Python\Python312\python.exe"
) do (
    if not defined PYTHON_EXE if exist "%%~fP" set "PYTHON_EXE=%%~fP"
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PYTHON_EXE (
            "%%P" -c "import sys" >nul 2>&1
            if not errorlevel 1 set "PYTHON_EXE=%%P"
        )
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('py -3.11 -c "import sys; print(sys.executable)" 2^>nul') do (
        if not defined PYTHON_EXE if exist "%%~fP" set "PYTHON_EXE=%%~fP"
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
        if not defined PYTHON_EXE if exist "%%~fP" set "PYTHON_EXE=%%~fP"
    )
)

if defined PYTHON_EXE exit /b 0
exit /b 1

:ensure_python
call :resolve_python
if not errorlevel 1 exit /b 0

echo Python no encontrado. Instalando runtime...
set "PYTHON_INSTALLER=%TEMP%\python_installer.exe"
call :download_file "%PYTHON_INSTALLER_URL%" "%PYTHON_INSTALLER%" "InstaCliOutbound-Start" || exit /b 1
"%PYTHON_INSTALLER%" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_test=0 SimpleInstall=1 Include_launcher=1
if errorlevel 1 (
    echo No se pudo instalar Python automaticamente.
    del "%PYTHON_INSTALLER%" 2>nul
    exit /b 1
)
del "%PYTHON_INSTALLER%" 2>nul

call :resolve_python
if errorlevel 1 (
    echo Python se instalo, pero no se pudo localizar python.exe.
    exit /b 1
)
exit /b 0

:check_for_updates
echo Chequeando actualizaciones...
set "LATEST_VERSION="
for /f "delims=" %%V in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; try { $release = Invoke-RestMethod -Headers @{'User-Agent'='InstaCliOutbound-Start'} -Uri 'https://api.github.com/repos/%PUBLIC_REPO%/releases/latest'; if ($release.tag_name) { $release.tag_name.TrimStart('v') } } catch { '' }"') do (
    if not defined LATEST_VERSION set "LATEST_VERSION=%%V"
)

if not defined LATEST_VERSION (
    echo No se pudo verificar actualizaciones. Continuando...
    exit /b 0
)

if "%LATEST_VERSION%"=="%CURRENT_VERSION%" (
    call :needs_agent_refresh
    if errorlevel 1 (
        echo Se detecto una instalacion local desincronizada. Reponiendo archivos del agente...
        call :download_and_extract_repo || exit /b 1
        call :needs_agent_refresh
        if errorlevel 1 (
            echo La reparacion local no pudo actualizar agent\launcher.py.
            exit /b 1
        )
        echo Reparacion local aplicada.
        exit /b 0
    )
    echo Ya tenes la ultima version.
    exit /b 0
)

echo Nueva version: %LATEST_VERSION%. Actualizando...
call :download_and_extract_repo || exit /b 1
call :download_file "%PUBLIC_START_URL%" "%BASE%\start_new.bat" "InstaCliOutbound-Start" || exit /b 1

> "%VERSION_FILE%" <nul set /p =%LATEST_VERSION%
copy /y "%BASE%\start_new.bat" "%BASE%\start.bat" >nul || exit /b 1
del "%BASE%\start_new.bat" 2>nul

echo Actualizacion aplicada. Reiniciando...
set "RESTART_TRIGGERED=1"
start "" "%BASE%\start.bat"
exit /b 0

:ensure_code_present
call :needs_agent_refresh
if not errorlevel 1 exit /b 0

echo La instalacion local esta incompleta o desincronizada. Reponiendo archivos del agente...
call :download_and_extract_repo || exit /b 1

call :needs_agent_refresh
if errorlevel 1 (
    echo La reposicion local no dejo un launcher HTTPS valido.
    exit /b 1
)

if not exist "%AGENT_MAIN_FILE%" (
    echo No se pudo restaurar agent\main.py.
    exit /b 1
)

if not exist "%AGENT_LAUNCHER_FILE%" (
    echo No se pudo restaurar agent\launcher.py.
    exit /b 1
)

if not exist "%AGENT_ENV_FILE%" (
    echo No se pudo restaurar agent\.env.
    exit /b 1
)

if not exist "%REQUIREMENTS_FILE%" (
    echo No se pudo restaurar worker\requirements.txt.
    exit /b 1
)

call :validate_worker_metadata_core || exit /b 1
exit /b 0

:needs_agent_refresh
if not exist "%AGENT_MAIN_FILE%" exit /b 1
if not exist "%AGENT_LAUNCHER_FILE%" exit /b 1
if not exist "%AGENT_ENV_FILE%" exit /b 1
if not exist "%REQUIREMENTS_FILE%" exit /b 1
findstr /c:"ssl_certfile=str(cert_path)" "%AGENT_LAUNCHER_FILE%" >nul 2>&1 || exit /b 1
findstr /c:"Agente activo en https://" "%AGENT_LAUNCHER_FILE%" >nul 2>&1 || exit /b 1
call :validate_worker_metadata_core >nul 2>&1 || exit /b 1
exit /b 0

:download_and_extract_repo
if exist "%BASE%\update.zip" del "%BASE%\update.zip" 2>nul
if exist "%BASE%\update_extracted" rmdir /s /q "%BASE%\update_extracted" 2>nul

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ProgressPreference='SilentlyContinue';" ^
    "$headers=@{Authorization='token %TOKEN%';Accept='application/vnd.github+json';'User-Agent'='InstaCliOutbound-Start'};" ^
    "Invoke-WebRequest -Headers $headers -Uri 'https://api.github.com/repos/%PRIVATE_REPO%/zipball/main' -OutFile '%BASE%\update.zip'"
if errorlevel 1 (
    echo No se pudo descargar la actualizacion del agente.
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Path '%BASE%\update.zip' -DestinationPath '%BASE%\update_extracted' -Force"
if errorlevel 1 (
    echo No se pudo extraer la actualizacion descargada.
    exit /b 1
)
del "%BASE%\update.zip" 2>nul

for /d %%I in ("%BASE%\update_extracted\*") do (
    if exist "%%~fI\agent" xcopy /e /h /i /y /q "%%~fI\agent" "%BASE%\agent\" >nul
    if exist "%%~fI\worker" xcopy /e /h /i /y /q "%%~fI\worker" "%BASE%\worker\" >nul
)

if exist "%BASE%\update_extracted" rmdir /s /q "%BASE%\update_extracted" 2>nul
exit /b 0

:sync_requirements
if not exist "%REQUIREMENTS_FILE%" (
    echo No existe el archivo de dependencias: "%REQUIREMENTS_FILE%".
    exit /b 1
)

call :compute_file_hash "%REQUIREMENTS_FILE%" CURRENT_REQ_HASH || exit /b 1
set "INSTALLED_REQ_HASH="
if exist "%REQUIREMENTS_STAMP%" set /p INSTALLED_REQ_HASH=<"%REQUIREMENTS_STAMP%"

call :validate_runtime_imports
set "IMPORTS_OK=%ERRORLEVEL%"

if /i "!CURRENT_REQ_HASH!"=="!INSTALLED_REQ_HASH!" if "!IMPORTS_OK!"=="0" (
    echo Dependencias de Python ya sincronizadas.
    exit /b 0
)

echo Sincronizando dependencias de Python...
"%PYTHON_EXE%" -m ensurepip --upgrade >nul 2>&1
"%PYTHON_EXE%" -m pip install --disable-pip-version-check --upgrade pip
if errorlevel 1 exit /b 1

"%PYTHON_EXE%" -m pip install --disable-pip-version-check -r "%REQUIREMENTS_FILE%"
if errorlevel 1 (
    echo No se pudieron instalar las dependencias necesarias.
    exit /b 1
)

call :validate_runtime_imports || exit /b 1
> "%REQUIREMENTS_STAMP%" <nul set /p =!CURRENT_REQ_HASH!
exit /b 0

:validate_runtime_imports
"%PYTHON_EXE%" -c "import fastapi, uvicorn, playwright, aiosqlite, pydantic, dotenv, psutil" >nul 2>&1
exit /b %ERRORLEVEL%

:ensure_mkcert
if exist "%BASE%\mkcert.exe" exit /b 0
echo Descargando mkcert...
call :download_file "%MKCERT_URL%" "%BASE%\mkcert.exe" "InstaCliOutbound-Start" || exit /b 1
exit /b 0

:ensure_certificates
if exist "%BASE%\cert.pem" if exist "%BASE%\key.pem" exit /b 0

echo Preparando certificados locales...
"%BASE%\mkcert.exe" -install
if errorlevel 1 (
    echo No se pudo instalar la CA local de mkcert.
    exit /b 1
)

"%BASE%\mkcert.exe" -cert-file "%BASE%\cert.pem" -key-file "%BASE%\key.pem" 127.0.0.1 localhost
if errorlevel 1 (
    echo No se pudieron generar cert.pem y key.pem.
    exit /b 1
)

if not exist "%BASE%\cert.pem" exit /b 1
if not exist "%BASE%\key.pem" exit /b 1
exit /b 0

:preflight_agent
echo Verificando agente...
call :validate_worker_metadata_core || exit /b 1
pushd "%BASE%"
set "INSTA_CLI_BASE=%BASE%"
"%PYTHON_EXE%" -c "import agent.main; import agent.launcher"
set "CHECK_EXIT=%ERRORLEVEL%"
popd
if not "%CHECK_EXIT%"=="0" (
    echo El agente no pudo completar la verificacion previa al arranque.
    exit /b 1
)
exit /b 0

:compute_file_hash
set "%~2="
for /f "delims=" %%H in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "(Get-FileHash -Algorithm SHA256 ''%~1'').Hash"') do (
    if not defined %~2 set "%~2=%%H"
)
if defined %~2 exit /b 0
exit /b 1

:validate_worker_metadata_core
if not exist "%WORKER_METADATA_STORE_FILE%" (
    echo Falta worker\metadata_store.py para validar el cache local.
    exit /b 1
)
if not exist "%WORKER_DATABASE_FILE%" (
    echo Falta worker\database.py para validar el esquema local.
    exit /b 1
)
findstr /c:"runtime_user_agent" "%WORKER_METADATA_STORE_FILE%" >nul 2>&1 || (
    echo worker\metadata_store.py esta desactualizado y no incluye runtime_user_agent.
    exit /b 1
)
findstr /c:"runtime_fingerprint_checked_at" "%WORKER_METADATA_STORE_FILE%" >nul 2>&1 || (
    echo worker\metadata_store.py esta desactualizado y no incluye runtime_fingerprint_checked_at.
    exit /b 1
)
findstr /c:"runtime_user_agent" "%WORKER_DATABASE_FILE%" >nul 2>&1 || (
    echo worker\database.py esta desactualizado y no incluye runtime_user_agent.
    exit /b 1
)
findstr /c:"runtime_fingerprint_checked_at" "%WORKER_DATABASE_FILE%" >nul 2>&1 || (
    echo worker\database.py esta desactualizado y no incluye runtime_fingerprint_checked_at.
    exit /b 1
)
exit /b 0

:download_file
set "DOWNLOAD_URL=%~1"
set "DOWNLOAD_DEST=%~2"
set "DOWNLOAD_UA=%~3"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ProgressPreference='SilentlyContinue';" ^
    "Invoke-WebRequest -Headers @{'User-Agent'='%DOWNLOAD_UA%'} -Uri '%DOWNLOAD_URL%' -OutFile '%DOWNLOAD_DEST%'"
exit /b %ERRORLEVEL%

:open_panel
echo Abriendo panel web...
start "" "%PANEL_URL%"
exit /b 0
