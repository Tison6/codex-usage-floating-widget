@echo off
chcp 65001 > nul
cd /d "%~dp0"
set "WIDGET_PYTHON=python.exe"
if exist "C:\ProgramData\Anaconda3\python.exe" set "WIDGET_PYTHON=C:\ProgramData\Anaconda3\python.exe"
if exist "C:\Python313\python.exe" set "WIDGET_PYTHON=C:\Python313\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "WIDGET_PYTHON=%~dp0.venv\Scripts\python.exe"
"%WIDGET_PYTHON%" "%~dp0main.py"
if errorlevel 1 (
    echo Startup failed. See error.log in this folder.
    echo To install dependencies, use the same Python with -m pip install -r requirements.txt
    pause
)
