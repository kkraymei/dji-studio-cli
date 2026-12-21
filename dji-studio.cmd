@echo off
setlocal
set "ROOT=%~dp0"
set "PYTHONPATH=%ROOT%src;%PYTHONPATH%"
if exist "%ROOT%.venv\Scripts\python.exe" goto local_venv
if defined DJI_STUDIO_PYTHON goto explicit_python
where py >nul 2>nul
if not errorlevel 1 goto py_launcher
where python >nul 2>nul
if not errorlevel 1 goto path_python
echo dji-studio: Python 3.11+ was not found. Create .venv or set DJI_STUDIO_PYTHON. 1>&2
exit /b 3
:local_venv
"%ROOT%.venv\Scripts\python.exe" -m dji_studio_cli %*
exit /b %ERRORLEVEL%
:explicit_python
"%DJI_STUDIO_PYTHON%" -m dji_studio_cli %*
exit /b %ERRORLEVEL%
:py_launcher
py -3 -m dji_studio_cli %*
exit /b %ERRORLEVEL%
:path_python
python -m dji_studio_cli %*
exit /b %ERRORLEVEL%
