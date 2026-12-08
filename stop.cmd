@echo off
"%~dp0.venv\Scripts\python.exe" "%~dp0server.py" --stop
exit /b %errorlevel%
