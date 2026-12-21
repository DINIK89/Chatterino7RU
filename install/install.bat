@echo off
rem Donation Tools Transitions - install for OBS Studio (Windows)
rem Close OBS before running this file.
set "DEST=%ProgramData%\obs-studio\plugins\dt-transitions"
echo Installing to: %DEST%
if not exist "%ProgramData%\obs-studio\plugins" mkdir "%ProgramData%\obs-studio\plugins"
xcopy /E /I /Y "%~dp0dt-transitions" "%DEST%" >nul
if errorlevel 1 (
  echo.
  echo FAILED. Try: right click install.bat - Run as administrator.
  pause
  exit /b 1
)
echo.
echo Done. Start OBS and check Scene Transitions: "+" - "Donation Tools Effect".
pause
