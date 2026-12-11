@echo off
title Hi-Res FLAC Bridge (Local)
cd /d "%~dp0"
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" server.py --host 127.0.0.1 --port 8787
) else (
    py -3 server.py --host 127.0.0.1 --port 8787
)
pause
