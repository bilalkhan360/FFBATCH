@echo off
setlocal enabledelayedexpansion
title FF Batch
cd /d "%~dp0"

rem ---- locate a python that can actually run a tkinter app ----
set "PY="

call :try "py -3"
call :try "python"
call :try "python3"
call :try "%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe"
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do call :try "%%~D\python.exe"
for /d %%D in ("%PROGRAMFILES%\Python3*") do call :try "%%~D\python.exe"

if not defined PY goto :nopython
if not exist "%~dp0ffbatch\ui.py" goto :nofiles

rem ---- one-time dependency: browser-grade TLS fingerprint ----
%PY% -c "import curl_cffi" >nul 2>&1
if errorlevel 1 (
    echo Installing one-time dependency ^(curl_cffi^)...
    %PY% -m pip install --quiet --disable-pip-version-check curl_cffi
)

rem prefer the windowed interpreter so no console flashes up
set "RUN=%PY%"
for %%I in ("%PY%") do if exist "%%~dpIpythonw.exe" set "RUN=%%~dpIpythonw.exe"

start "" %RUN% "%~dp0run.pyw"
exit /b 0

:try
if defined PY exit /b 0
if not exist "%~1" if not "%~1"=="%~1" exit /b 0
%~1 -c "import tkinter" >nul 2>&1 && set "PY=%~1"
exit /b 0

:nopython
cls
echo.
echo   Python 3 with tkinter was not found on this machine.
echo.
echo   Install it from python.org and tick "Add python.exe to PATH",
echo   then run this file again. Nothing else is required.
echo.
pause
exit /b 1

:nofiles
echo Missing ffbatch folder next to this script.
pause
exit /b 1
