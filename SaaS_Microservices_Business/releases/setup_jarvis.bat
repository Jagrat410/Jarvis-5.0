@echo off
setlocal
if "%~1"=="" (
  echo Usage: setup_jarvis.bat path\to\product.exe [arguments]
  exit /b 2
)
if not exist "%~1" (
  echo Product executable not found: %~1
  exit /b 3
)
set "APP_EXE=%~1"
shift
start "" "%APP_EXE%" %*
