@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "EXE_PATH=%APP_DIR%\Disky.exe"
set "ICON_PATH=%APP_DIR%\app.ico"
set "TARGET_CFG=%APP_DIR%\config.json"
set "EXAMPLE_CFG=%APP_DIR%\config.example.json"

echo ========================================================
echo   Установка и настройка: Disky (DICOM Media Utility)
echo ========================================================
echo Папка установки: "%APP_DIR%"
echo.

if not exist "%APP_DIR%\logs" mkdir "%APP_DIR%\logs"
if not exist "%APP_DIR%\temp_burn" mkdir "%APP_DIR%\temp_burn"

set "EXT_CFG="
if defined SFX_SOURCE if exist "%SFX_SOURCE%\config.json" set "EXT_CFG=%SFX_SOURCE%\config.json"
if not defined EXT_CFG if exist "%CD%\config.json" set "EXT_CFG=%CD%\config.json"

if defined EXT_CFG (
    if /I not "%EXT_CFG%"=="%TARGET_CFG%" (
        echo Найден внешний файл настроек:
        echo   "%EXT_CFG%"
        choice /C YN /M "Использовать этот config.json вместо стандартного"
        if not errorlevel 2 (
            copy /y "%EXT_CFG%" "%TARGET_CFG%" >nul
            echo Внешний config.json успешно применен!
        )
        echo.
    )
)

if not exist "%TARGET_CFG%" (
    if exist "%EXAMPLE_CFG%" (
        copy /y "%EXAMPLE_CFG%" "%TARGET_CFG%" >nul
        echo Создан базовый config.json из шаблона config.example.json.
        echo.
    )
)

if exist "%TARGET_CFG%" (
    echo Настройка AE Title ^(имени рабочей станции для PACS^):
    echo   1 - Оставить текущий из config.json
    echo   2 - Использовать имя этого компьютера ^(%COMPUTERNAME%^)
    echo   3 - Ввести новый LOCAL_AET вручную ^(например, DISKY_REG2^)
    echo.
    choice /C 123 /N /M "Выберите вариант [1, 2 или 3]: "

    set "NEW_AET="
    if errorlevel 3 (
        set /p "NEW_AET=Введите новый LOCAL_AET (латиницей, без пробелов): "
    ) else if errorlevel 2 (
        set "NEW_AET=%COMPUTERNAME%"
    )

    if defined NEW_AET (
        set "NEW_AET=!NEW_AET: =_!"
        powershell -NoProfile -ExecutionPolicy Bypass -Command ^
            "$p = $env:TARGET_CFG; $v = $env:NEW_AET;" ^
            "$j = Get-Content -LiteralPath $p -Raw -Encoding UTF8 | ConvertFrom-Json;" ^
            "if ($j.PACS_SERVERS) { foreach ($s in $j.PACS_SERVERS) { $s.local_aet = $v } };" ^
            "if ($null -ne $j.LOCAL_AET) { $j.LOCAL_AET = $v };" ^
            "$out = $j | ConvertTo-Json -Depth 10;" ^
            "[IO.File]::WriteAllText($p, $out, (New-Object Text.UTF8Encoding($false)))"
        echo Установлен LOCAL_AET: !NEW_AET!
    )
    echo.
)

echo Создание ярлыка Disky на Рабочем столе...
set "VBS_TMP=%TEMP%\make_disky_lnk.vbs"
> "%VBS_TMP%" (
    echo Set ws = CreateObject("WScript.Shell"^)
    echo desk = ws.SpecialFolders("Desktop"^)
    echo Set lnk = ws.CreateShortcut(desk ^& "\Disky.lnk"^)
    echo lnk.TargetPath = "%EXE_PATH%"
    echo lnk.WorkingDirectory = "%APP_DIR%"
    if exist "%ICON_PATH%" echo lnk.IconLocation = "%ICON_PATH%"
    echo lnk.Save
)
cscript //nologo "%VBS_TMP%"
if exist "%VBS_TMP%" del /f /q "%VBS_TMP%" >nul

echo.
choice /C YN /M "Включить автозапуск Disky при входе в Windows"
if errorlevel 2 goto :RUN_APP
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "Disky" /t REG_SZ /d "\"%EXE_PATH%\"" /f >nul
echo Автозапуск успешно включен!

:RUN_APP
echo.
echo Запуск Disky...
if exist "%EXE_PATH%" start "" "%EXE_PATH%"
pause
exit /b 0
