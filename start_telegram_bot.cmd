@echo off
cd /d "C:\Users\6658o6\david-local"
if not exist logs mkdir logs
echo === START %date% %time% === >> logs\stdout.log
"C:\Program Files\Python314\python.exe" telegram_bridge.py >> logs\stdout.log 2>> logs\stderr.log
echo === EXIT %date% %time% (code %errorlevel%) === >> logs\stdout.log