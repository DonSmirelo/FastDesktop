@echo off
setlocal
cd /d "%~dp0" || exit /b 1
where py.exe >nul 2>nul || goto plain
py -3.13-64 -c "import struct, sys; sys.exit(0 if struct.calcsize('P') == 8 else 1)" >nul 2>nul && (py -3.13-64 setup_plugin.py & goto done)
py -3.14-64 -c "import struct, sys; sys.exit(0 if struct.calcsize('P') == 8 else 1)" >nul 2>nul && (py -3.14-64 setup_plugin.py & goto done)
:plain
where python.exe >nul 2>nul || goto missing
python setup_plugin.py
goto done
:missing
echo Install 64-bit Python 3.13 or 3.14 from python.org, then run setup.cmd again.
exit /b 1
:done
if errorlevel 1 (echo Setup failed. & exit /b 1)
echo FastDesktop is ready. See README.md for connection instructions.
exit /b 0
