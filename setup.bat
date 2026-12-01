@echo off
rem Multimodal Claw Assistant - Windows setup & launch wizard.
rem   setup.bat            interactive setup, then start
rem   setup.bat start      start again with the saved choices
rem   setup.bat stop       stop Docker services / tunnels
rem Options: -Mode docker^|native  -Https local^|lan^|tailscale^|cloudflare  -Yes
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup.ps1" %*
exit /b %ERRORLEVEL%
