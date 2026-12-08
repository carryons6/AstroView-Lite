@echo off
rem Undo the FITS file association made by the other .bat file.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0register_windows.ps1" -Unregister
pause
