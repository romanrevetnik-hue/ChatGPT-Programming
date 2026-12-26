@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
title Build Pz Downloads

python -m pip install -r requirements.txt
if errorlevel 1 goto :failed

python -m pip install --upgrade pyinstaller
if errorlevel 1 goto :failed

python -m PyInstaller --noconfirm --clean --onefile --windowed --icon assets\pz-downloads.ico --add-data "assets\pz-downloads.png;assets" --name "Pz_Downloads" --log-level INFO main.py
if errorlevel 1 goto :failed

if not exist "dist\Pz_Downloads.exe" goto :failed
for %%F in ("dist\Pz_Downloads.exe") do if %%~zF LEQ 0 goto :failed

echo Build succeeded: dist\Pz_Downloads.exe
if not defined CI pause
exit /b 0

:failed
echo Build failed. Review the PyInstaller output above.
if not defined CI pause
exit /b 1