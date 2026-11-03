@echo off
set "PYTHONPATH=%~dp0src"
set "ASTROVIEW_ENV=%USERPROFILE%\anaconda3\envs\astroview-release"
if exist "%ASTROVIEW_ENV%\pythonw.exe" (
  set "PATH=%ASTROVIEW_ENV%\Library\bin;%PATH%"
  start "" "%ASTROVIEW_ENV%\pythonw.exe" -m astroview_lite %*
) else (
  start "" pythonw -m astroview_lite %*
)
