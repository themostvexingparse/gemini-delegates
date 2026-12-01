@echo off
rem Opens the agyconsole (live, scrollable console for agyfleet Gemini agents) in its own window.
rem Usage: agyconsole.bat [REPO]   (default: the current directory)
set "REPO=%~1"
if "%REPO%"=="" set "REPO=%CD%"
start "agyconsole: %REPO%" cmd /k "chcp 65001 >nul & set PYTHONIOENCODING=utf-8 & python "%~dp0agyconsole.py" "%REPO%""
