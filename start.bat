@echo off
title Insta CLI Outbound - Agente
echo ================================
echo   Insta CLI Outbound
echo ================================
echo.

set BASE=%USERPROFILE%\InstaCliOutbound
set TOKEN=TU_TOKEN_AQUI
set PRIVATE_REPO=chadhellkerley-code/insta_cli_outbound
set PUBLIC_REPO=chadhellkerley-code/insta_cli_outbound_actualizaciones
set VERSION_FILE=%BASE%\version.txt
set CURRENT_VERSION=1.0.0

:: Leer version local
if exist "%VERSION_FILE%" (
    set /p CURRENT_VERSION=<"%VERSION_FILE%"
)

echo Version actual: %CURRENT_VERSION%
echo Chequeando actualizaciones...

:: Chequear GitHub API
curl -s -o "%BASE%\release.json" ^
  https://api.github.com/repos/%PUBLIC_REPO%/releases/latest

:: Extraer version latest
for /f "delims=" %%i in ('powershell -Command ^
  "(Get-Content '%BASE%\release.json' | ConvertFrom-Json).tag_name -replace 'v',''"') do set LATEST_VERSION=%%i

if "%LATEST_VERSION%"=="%CURRENT_VERSION%" (
    echo Ya tenes la ultima version.
    goto START_AGENT
)

if "%LATEST_VERSION%"=="" (
    echo No se pudo verificar actualizaciones. Continuando...
    goto START_AGENT
)

echo Nueva version: %LATEST_VERSION%. Actualizando...

:: Descargar nuevo codigo del repo privado
curl -L -H "Authorization: token %TOKEN%" -H "Accept: application/vnd.github.v3.raw" ^
  https://api.github.com/repos/%PRIVATE_REPO%/zipball/main ^
  -o "%BASE%\update.zip"

:: Extraer y reemplazar agent/ y worker/
powershell -Command "Expand-Archive -Path '%BASE%\update.zip' -DestinationPath '%BASE%\update_extracted' -Force"
del "%BASE%\update.zip"

for /d %%i in ("%BASE%\update_extracted\*") do (
    if exist "%%i\agent" xcopy /e /y /q "%%i\agent" "%BASE%\agent\"
    if exist "%%i\worker" xcopy /e /y /q "%%i\worker" "%BASE%\worker\"
)
rmdir /s /q "%BASE%\update_extracted"

:: Descargar nuevo start.bat
curl -L -o "%BASE%\start_new.bat" ^
  https://raw.githubusercontent.com/%PUBLIC_REPO%/main/start.bat

:: Guardar nueva version y reiniciar
echo %LATEST_VERSION% > "%VERSION_FILE%"
copy /y "%BASE%\start_new.bat" "%BASE%\start.bat"
del "%BASE%\start_new.bat"
echo Actualizacion aplicada. Reiniciando...
start "" "%BASE%\start.bat"
exit

:START_AGENT
echo.
echo Agente activo en http://127.0.0.1:43125
echo Cerra esta ventana para detener el agente.
echo.
set INSTA_CLI_BASE=%BASE%
cd /d "%BASE%"
python -m uvicorn agent.main:app --host 127.0.0.1 --port 43125
pause
