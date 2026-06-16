@echo off
REM Batch wrapper to run 8-band workflow verification tests
REM This script will verify that the 8-band logical naming workflow is properly implemented

setlocal enabledelayedexpansion

echo.
echo ========================================================================
echo HLS-GRiTS 8-Band Workflow Verification
echo ========================================================================
echo.

REM Find Python installation
for /f "delims=" %%i in ('where python 2^>nul') do (
    set "PYTHON=%%i"
    goto :python_found
)

REM If not in PATH, try common locations
if not defined PYTHON (
    if exist "C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python312\python.exe" (
        set "PYTHON=C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python312\python.exe"
    )
)

if not defined PYTHON (
    echo ERROR: Python not found in PATH or common locations
    echo Please ensure Python 3.12+ is installed and in your PATH
    pause
    exit /b 1
)

:python_found
echo INFO: Using Python from: !PYTHON!
!PYTHON! --version
echo.

REM Run the verification script
echo Running verification tests...
echo.
cd /d "%~dp0"
!PYTHON! verify_8bands_workflow.py

pause
