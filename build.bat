@echo off
chcp 65001 >nul
echo ==================================================
echo   1. Сборка Disky в EXE с иконкой
echo ==================================================

set ICON_ARG=
if exist "app.ico" (
    set ICON_ARG=--icon "app.ico"
    echo [INFO] Найдена иконка app.ico — будет вшита в EXE.
) else (
    echo [WARN] Файл app.ico не найден в корне проекта, сборка со стандартной иконкой.
)

py -m PyInstaller --noconfirm --clean ^
    --onefile ^
    --noconsole ^
    %ICON_ARG% ^
    --name "Disky" ^
    --add-data "templates;templates" ^
    --add-data "static;static" ^
    --hidden-import "app" ^
    --hidden-import "worker" ^
    --hidden-import "dicom_client" ^
    --hidden-import "hardware" ^
    --hidden-import "config" ^
    --hidden-import "uvicorn.logging" ^
    --hidden-import "uvicorn.loops" ^
    --hidden-import "uvicorn.loops.auto" ^
    --hidden-import "uvicorn.protocols" ^
    --hidden-import "uvicorn.protocols.http" ^
    --hidden-import "uvicorn.protocols.http.auto" ^
    --hidden-import "uvicorn.protocols.websockets" ^
    --hidden-import "uvicorn.protocols.websockets.auto" ^
    --hidden-import "uvicorn.lifespan" ^
    --hidden-import "uvicorn.lifespan.on" ^
    --hidden-import "win32timezone" ^
    --hidden-import "pythoncom" ^
    --hidden-import "win32com.client" ^
    run_server.py

if errorlevel 1 (
    echo.
    echo [ОШИБКА] Сборка EXE завершилась неудачно!
    pause
    exit /b 1
)

echo.
echo ==================================================
echo   2. Подготовка чистого дистрибутива в release\Disky\
echo ==================================================

if exist "release" rmdir /s /q "release"
mkdir "release\Disky"
mkdir "release\Disky\logs"

copy /y "dist\Disky.exe" "release\Disky\" >nul
if exist "app.ico" copy /y "app.ico" "release\Disky\" >nul
if exist "config.json" copy /y "config.json" "release\Disky\" >nul
if exist "config.example.json" copy /y "config.example.json" "release\Disky\" >nul
if exist "setup_desktop.bat" copy /y "setup_desktop.bat" "release\Disky\" >nul
if exist "README.md" copy /y "README.md" "release\Disky\" >nul

xcopy /e /i /y "dcmtk" "release\Disky\dcmtk" >nul
xcopy /e /i /y "7z" "release\Disky\7z" >nul
xcopy /e /i /y "viewer_template" "release\Disky\viewer_template" >nul
if exist "viewer_weasis" xcopy /e /i /y "viewer_weasis" "release\Disky\viewer_weasis" >nul

echo [ГОТОВО] Чистый дистрибутив собран в папке: release\Disky\
echo.
pause
