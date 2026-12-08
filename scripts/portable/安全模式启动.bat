@echo off
rem Start AstroView Lite in safe mode: no plugins, always a new window.
start "" "%~dp0AstroViewLite.exe" --safe-mode %*
