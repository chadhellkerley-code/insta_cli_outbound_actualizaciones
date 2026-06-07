@echo off
setlocal EnableExtensions

set "ROOT_DIR=%~dp0"
set "PYTHON_EXE=python"

pushd "%ROOT_DIR%" >nul
%PYTHON_EXE% scripts\build_standalone_agent.py %*
set "EXIT_CODE=%ERRORLEVEL%"
popd >nul

if not "%EXIT_CODE%"=="0" (
    echo.
    echo El build standalone fallo.
    exit /b %EXIT_CODE%
)

echo.
echo Build standalone completado.
exit /b 0
