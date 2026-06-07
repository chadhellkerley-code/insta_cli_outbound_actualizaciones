@echo off
setlocal EnableExtensions EnableDelayedExpansion

call :require_admin
if errorlevel 1 exit /b 0

call :main
set "EXIT_CODE=%ERRORLEVEL%"
endlocal & exit /b %EXIT_CODE%

:main
title Insta CLI Outbound - Instalador
echo ================================
echo   Insta CLI Outbound - Setup
echo ================================
echo.

set "BASE=%USERPROFILE%\InstaCliOutbound"
set "SCRIPT_DIR=%~dp0"
if not defined GITHUB_TOKEN set "GITHUB_TOKEN="
set "TOKEN=%GITHUB_TOKEN%"
set "PRIVATE_REPO=chadhellkerley-code/insta_cli_outbound"
set "PUBLIC_REPO=chadhellkerley-code/insta_cli_outbound_actualizaciones"
set "PUBLIC_START_URL=https://raw.githubusercontent.com/chadhellkerley-code/insta_cli_outbound_actualizaciones/main/start.bat"
set "PYTHON_INSTALLER_URL=https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe"
set "MKCERT_URL=https://github.com/FiloSottile/mkcert/releases/download/v1.4.4/mkcert-v1.4.4-windows-amd64.exe"
set "AGENT_MAIN_FILE=%BASE%\agent\main.py"
set "AGENT_LAUNCHER_FILE=%BASE%\agent\launcher.py"
set "AGENT_ENV_FILE=%BASE%\agent\.env"
set "REQUIREMENTS_FILE=%BASE%\worker\requirements.txt"
set "WORKER_METADATA_STORE_FILE=%BASE%\worker\metadata_store.py"
set "WORKER_DATABASE_FILE=%BASE%\worker\database.py"
set "REQUIREMENTS_STAMP=%BASE%\runtime\requirements.sha256"
set "PYTHON_EXE="
set "CHROME_EXE="

call :ensure_python || goto :fail
call :prepare_base || goto :fail
call :download_code || goto :fail
call :ensure_directories || goto :fail
call :sync_requirements || goto :fail
call :ensure_mkcert || goto :fail
call :ensure_certificates || goto :fail
call :download_start_script || goto :fail
call :write_version || goto :fail
call :create_shortcut || goto :fail
call :preflight_agent || goto :fail

echo.
echo ================================
echo   Instalacion completada!
echo   Usa el acceso directo del
echo   escritorio para iniciar.
echo ================================
pause
exit /b 0

:fail
echo.
echo La instalacion no se pudo completar.
echo Corregi el error indicado arriba y volve a ejecutar este instalador.
pause
exit /b 1

:require_admin
net session >nul 2>&1
if errorlevel 1 (
    echo Solicitando permisos de administrador...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 1
)
exit /b 0

:prepare_base
if not exist "%BASE%" mkdir "%BASE%" || exit /b 1
exit /b 0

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
if not errorlevel 1 (
    echo Python encontrado en "%PYTHON_EXE%".
    exit /b 0
)

echo Python no encontrado. Instalando...
set "PYTHON_INSTALLER=%TEMP%\python_installer.exe"
call :download_file "%PYTHON_INSTALLER_URL%" "%PYTHON_INSTALLER%" "InstaCliOutbound-Setup" || exit /b 1
"%PYTHON_INSTALLER%" /quiet InstallAllUsers=1 PrependPath=1 Include_pip=1 Include_test=0 SimpleInstall=1 Include_launcher=1 InstallLauncherAllUsers=1
if errorlevel 1 (
    echo No se pudo instalar Python.
    del "%PYTHON_INSTALLER%" 2>nul
    exit /b 1
)
del "%PYTHON_INSTALLER%" 2>nul

call :resolve_python
if errorlevel 1 (
    echo Python se instalo, pero no se pudo localizar python.exe.
    exit /b 1
)

echo Python instalado correctamente en "%PYTHON_EXE%".
exit /b 0

:download_code
echo.
if exist "%SCRIPT_DIR%agent\launcher.py" if exist "%SCRIPT_DIR%agent\.env" if exist "%SCRIPT_DIR%worker\requirements.txt" (
    echo Copiando codigo local del agente...
    if exist "%BASE%\agent" rmdir /s /q "%BASE%\agent" 2>nul
    if exist "%BASE%\worker" rmdir /s /q "%BASE%\worker" 2>nul
    xcopy /e /h /i /y /q "%SCRIPT_DIR%agent" "%BASE%\agent\" >nul || exit /b 1
    xcopy /e /h /i /y /q "%SCRIPT_DIR%worker" "%BASE%\worker\" >nul || exit /b 1
    goto :download_code_validate
)

echo Descargando agente...
if exist "%BASE%\agent_code.zip" del "%BASE%\agent_code.zip" 2>nul
if exist "%BASE%\extracted" rmdir /s /q "%BASE%\extracted" 2>nul

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ProgressPreference='SilentlyContinue';" ^
    "$headers=@{Authorization='token %TOKEN%';Accept='application/vnd.github+json';'User-Agent'='InstaCliOutbound-Setup'};" ^
    "Invoke-WebRequest -Headers $headers -Uri 'https://api.github.com/repos/%PRIVATE_REPO%/zipball/main' -OutFile '%BASE%\agent_code.zip'"
if errorlevel 1 (
    echo No se pudo descargar el codigo del agente.
    exit /b 1
)

echo Extrayendo archivos...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Path '%BASE%\agent_code.zip' -DestinationPath '%BASE%\extracted' -Force"
if errorlevel 1 (
    echo No se pudo extraer el codigo descargado.
    exit /b 1
)
del "%BASE%\agent_code.zip" 2>nul

for /d %%I in ("%BASE%\extracted\*") do (
    if exist "%%~fI\agent" xcopy /e /h /i /y /q "%%~fI\agent" "%BASE%\agent\" >nul
    if exist "%%~fI\worker" xcopy /e /h /i /y /q "%%~fI\worker" "%BASE%\worker\" >nul
)

if exist "%BASE%\extracted" rmdir /s /q "%BASE%\extracted" 2>nul

:download_code_validate
if not exist "%AGENT_MAIN_FILE%" (
    echo No se encontro agent\main.py luego de extraer el codigo.
    exit /b 1
)

if not exist "%AGENT_LAUNCHER_FILE%" (
    echo No se encontro agent\launcher.py luego de extraer el codigo.
    exit /b 1
)

if not exist "%AGENT_ENV_FILE%" (
    echo No se encontro agent\.env luego de extraer el codigo.
    exit /b 1
)

if not exist "%REQUIREMENTS_FILE%" (
    echo No se encontro worker\requirements.txt luego de extraer el codigo.
    exit /b 1
)

call :validate_worker_metadata_core || exit /b 1
call :validate_https_launcher || exit /b 1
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

echo.
echo Instalando dependencias de Python...
"%PYTHON_EXE%" -m ensurepip --upgrade >nul 2>&1
"%PYTHON_EXE%" -m pip install --disable-pip-version-check --upgrade pip
if errorlevel 1 exit /b 1

"%PYTHON_EXE%" -m pip install --disable-pip-version-check -r "%REQUIREMENTS_FILE%"
if errorlevel 1 (
    echo No se pudieron instalar las dependencias del agente.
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
echo.
echo Descargando mkcert...
call :download_file "%MKCERT_URL%" "%BASE%\mkcert.exe" "InstaCliOutbound-Setup" || exit /b 1
exit /b 0

:ensure_certificates
if exist "%BASE%\cert.pem" if exist "%BASE%\key.pem" (
    echo Certificados locales ya presentes.
    exit /b 0
)

echo.
echo Instalando certificado SSL local...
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

:download_start_script
echo.
if exist "%SCRIPT_DIR%start.bat" (
    echo Copiando acceso de arranque local...
    copy /y "%SCRIPT_DIR%start.bat" "%BASE%\start.bat" >nul || exit /b 1
) else (
    echo Descargando acceso de arranque...
    call :download_file "%PUBLIC_START_URL%" "%BASE%\start.bat" "InstaCliOutbound-Setup" || exit /b 1
)

call :validate_start_script || exit /b 1
exit /b 0

:write_version
set "VERSION_TO_WRITE="
for /f "delims=" %%V in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; try { $release = Invoke-RestMethod -Headers @{'User-Agent'='InstaCliOutbound-Setup'} -Uri 'https://api.github.com/repos/%PUBLIC_REPO%/releases/latest'; if ($release.tag_name) { $release.tag_name.TrimStart('v') } } catch { '' }"') do (
    if not defined VERSION_TO_WRITE set "VERSION_TO_WRITE=%%V"
)
if not defined VERSION_TO_WRITE set "VERSION_TO_WRITE=1.0.0"
> "%BASE%\version.txt" <nul set /p =!VERSION_TO_WRITE!
exit /b 0

:create_shortcut
echo.
echo Creando acceso directo...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$desktop=[Environment]::GetFolderPath('Desktop');" ^
    "$shell=New-Object -ComObject WScript.Shell;" ^
    "$shortcut=$shell.CreateShortcut((Join-Path $desktop 'Insta CLI Outbound.lnk'));" ^
    "$shortcut.TargetPath='%BASE%\start.bat';" ^
    "$shortcut.WorkingDirectory='%BASE%';" ^
    "$shortcut.IconLocation='%SystemRoot%\System32\shell32.dll,220';" ^
    "$shortcut.Save()"
if errorlevel 1 (
    echo No se pudo crear el acceso directo del escritorio.
    exit /b 1
)
exit /b 0

:preflight_agent
echo.
echo Verificando arranque del agente...
call :validate_worker_metadata_core || exit /b 1
pushd "%BASE%"
set "INSTA_CLI_BASE=%BASE%"
"%PYTHON_EXE%" -c "import agent.main; import agent.launcher"
set "CHECK_EXIT=%ERRORLEVEL%"
popd
if not "%CHECK_EXIT%"=="0" (
    echo El agente no pudo pasar la verificacion final.
    exit /b 1
)

call :validate_https_launcher || exit /b 1
exit /b 0

:compute_file_hash
set "%~2="
for /f "delims=" %%H in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "(Get-FileHash -Algorithm SHA256 ''%~1'').Hash"') do (
    if not defined %~2 set "%~2=%%H"
)
if defined %~2 exit /b 0
exit /b 1

:download_file
set "DOWNLOAD_URL=%~1"
set "DOWNLOAD_DEST=%~2"
set "DOWNLOAD_UA=%~3"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
    "$ProgressPreference='SilentlyContinue';" ^
    "Invoke-WebRequest -Headers @{'User-Agent'='%DOWNLOAD_UA%'} -Uri '%DOWNLOAD_URL%' -OutFile '%DOWNLOAD_DEST%'"
exit /b %ERRORLEVEL%

:validate_start_script
findstr /c:"-m agent.launcher" "%BASE%\start.bat" >nul 2>&1 || (
    echo El start.bat disponible no usa agent.launcher.
    exit /b 1
)
findstr /c:"--port 43125" "%BASE%\start.bat" >nul 2>&1 || (
    echo El start.bat disponible no usa el puerto local esperado.
    exit /b 1
)
call :validate_worker_metadata_core || exit /b 1
call :validate_https_launcher || exit /b 1
exit /b 0

:validate_https_launcher
if not exist "%AGENT_LAUNCHER_FILE%" (
    echo Falta agent\launcher.py para validar el arranque HTTPS local.
    exit /b 1
)
findstr /c:"ssl_certfile=str(cert_path)" "%AGENT_LAUNCHER_FILE%" >nul 2>&1 || (
    echo El launcher instalado no incluye configuracion HTTPS.
    exit /b 1
)
findstr /c:"Agente activo en https://" "%AGENT_LAUNCHER_FILE%" >nul 2>&1 || (
    echo El launcher instalado no anuncia el endpoint HTTPS esperado.
    exit /b 1
)
exit /b 0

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
