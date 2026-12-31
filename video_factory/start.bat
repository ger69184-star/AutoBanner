@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title AutoBanner

rem --- Виртуальное окружение: .venv или venv рядом с app.py (если есть) ---
if exist ".venv\Scripts\activate.bat" (
    call ".venv\Scripts\activate.bat"
) else if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
) else (
    echo [i] Виртуальное окружение не найдено, используется системный Python.
)

where python >nul 2>nul
if errorlevel 1 (
    echo [X] Python не найден в PATH. Установите Python 3.10+ и отметьте "Add to PATH".
    pause
    exit /b 1
)

rem --- Открыть браузер через 3 секунды, пока поднимается сервер ---
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:8000'"

echo AutoBanner: http://127.0.0.1:8000   (остановка: Ctrl+C)
python -m uvicorn app:app --host 127.0.0.1 --port 8000
if errorlevel 1 (
    echo [X] Сервер завершился с ошибкой.
    pause
)
endlocal
