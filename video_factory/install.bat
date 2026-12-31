@echo off
rem Установка AutoBanner для Windows.
rem   install.bat            - полная установка (с easyocr, распознаванием и браузером)
rem   install.bat --light    - без easyocr
rem   install.bat --no-browser - без Chromium (публикация в TikTok недоступна)
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title AutoBanner - установка

set "LIGHT=0"
set "NO_BROWSER=0"
for %%A in (%*) do (
    if /I "%%A"=="--light" set "LIGHT=1"
    if /I "%%A"=="--no-browser" set "NO_BROWSER=1"
)

echo.
echo == 1/6 Проверка Python
set "PYEXE="
where py >nul 2>nul && set "PYEXE=py -3"
if not defined PYEXE (
    where python >nul 2>nul && set "PYEXE=python"
)
if not defined PYEXE (
    echo [X] Python не найден. Скачайте Python 3.10+ с python.org и отметьте "Add to PATH".
    pause
    exit /b 1
)
%PYEXE% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if errorlevel 1 (
    echo [X] Нужен Python 3.10 или новее.
    pause
    exit /b 1
)

echo.
echo == 2/6 Виртуальное окружение .venv
if not exist ".venv\Scripts\python.exe" (
    %PYEXE% -m venv .venv
    if errorlevel 1 (
        echo [X] Не удалось создать .venv.
        pause
        exit /b 1
    )
)
set "VPY=.venv\Scripts\python.exe"
"%VPY%" -m pip install --upgrade pip -q
if errorlevel 1 echo [!] pip не обновился - продолжаем со старым.

echo.
echo == 3/6 Пакеты из requirements.txt
set "REQ=requirements.txt"
if "%LIGHT%"=="1" (
    findstr /V /I /B "easyocr" requirements.txt > .requirements-light.txt
    set "REQ=.requirements-light.txt"
    echo Режим --light: easyocr пропущен
)
"%VPY%" -m pip install -r "%REQ%"
set "PIP_RC=%errorlevel%"
if exist .requirements-light.txt del /q .requirements-light.txt
if not "%PIP_RC%"=="0" (
    echo [X] Пакеты не установились. Посмотрите ошибку выше.
    pause
    exit /b 1
)

echo.
echo == 4/6 Браузер Chromium (для публикации в TikTok)
if "%NO_BROWSER%"=="1" (
    echo Пропущено ^(--no-browser^)
) else (
    "%VPY%" -m playwright install chromium
    if errorlevel 1 echo [!] Chromium не установился. Нарезка работает, TikTok - нет. Повторить: .venv\Scripts\python -m playwright install chromium
)

echo.
echo == 5/6 Папки проекта
for %%D in (assets\banners assets\backgrounds\acc_1 assets\backgrounds\acc_2 assets\backgrounds\acc_3 assets\music queue\acc_1 queue\acc_2 queue\acc_3 uploaded\acc_1 uploaded\acc_2 uploaded\acc_3 sessions work) do (
    if not exist "%%D" mkdir "%%D"
)
echo Готово

echo.
echo == 6/6 Проверка окружения
where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo [!] FFmpeg не найден в PATH. Установите: winget install Gyan.FFmpeg
    echo     либо укажите путь к ffmpeg.exe в config.json ^(ffmpeg.binary^).
)
"%VPY%" doctor.py --quick

echo.
echo Установка завершена.
echo Запуск: start.bat   Проверка: .venv\Scripts\python doctor.py
pause
exit /b 0
