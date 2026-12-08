@echo off
rem Make AstroView Lite open .fits .fit .fts .fz files for the current user (no admin rights needed).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0register_windows.ps1" -Exe "%~dp0AstroViewLite.exe"
pause
