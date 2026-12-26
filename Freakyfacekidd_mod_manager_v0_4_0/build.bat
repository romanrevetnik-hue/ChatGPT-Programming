@echo off
chcp 65001 >nul
title Build FreakyFacekidd Mod Manager
python -m pip install --upgrade pyinstaller
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "FreakyFacekidd_Mod_Manager" main.py
echo.
echo Build finished. EXE: dist\FreakyFacekidd_Mod_Manager.exe
pause
