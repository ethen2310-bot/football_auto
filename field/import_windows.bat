@echo off
cd /d "%~dp0.."
set "FIELD_CACHE=%CD%\field\inbox"
if not exist "%FIELD_CACHE%" mkdir "%FIELD_CACHE%"
python field\collect.py && start "" index.html
pause
