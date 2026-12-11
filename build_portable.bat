@echo off
setlocal enabledelayedexpansion

REM ============================================================================
REM  VozIn (VozInVídeo) — Script de Build 100% Portable (TCE-PE)
REM  Gera pasta final pronta para distribuição sem instalador (NUNCA --onefile).
REM
REM  Uso:
REM    build_portable.bat              -> Usa PyInstaller --onedir (padrão rápido)
REM    build_portable.bat nuitka       -> Compila em C nativo com Nuitka --standalone
REM    build_portable.bat pyinstaller  -> Usa PyInstaller --onedir
REM ============================================================================

set "MODE=%~1"
if "%MODE%"=="" set "MODE=pyinstaller"

set "ROOT_DIR=%~dp0"
set "OUT_DIR=%ROOT_DIR%dist_portable\VozIn_Portable"

echo.
echo ============================================================================
echo   VozIn Broadcast Suite (TCE-PE) - Build Portable [%MODE%]
echo ============================================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERRO] Python nao encontrado no PATH. Instale Python 3.11+ ou ative o venv.
    exit /b 1
)

if exist "%OUT_DIR%" (
    echo [INFO] Limpando build anterior em "%OUT_DIR%"...
    rmdir /s /q "%OUT_DIR%"
)
mkdir "%OUT_DIR%"
mkdir "%OUT_DIR%\config"
mkdir "%OUT_DIR%\assets"

if /i "%MODE%"=="nuitka" goto BUILD_NUITKA
if /i "%MODE%"=="pyinstaller" goto BUILD_PYINSTALLER

echo [ERRO] Modo desconhecido: "%MODE%". Use "pyinstaller" ou "nuitka".
exit /b 1

:BUILD_PYINSTALLER
echo [1/4] Verificando PyInstaller...
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando PyInstaller...
    python -m pip install --upgrade pyinstaller
)

echo [2/4] Compilando VozInCore (--onedir, modo GUI sem console)...
python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onedir ^
    --windowed ^
    --name VozInCore ^
    --distpath "%OUT_DIR%" ^
    --workpath "%ROOT_DIR%build_tmp\core" ^
    --specpath "%ROOT_DIR%build_tmp" ^
    --hidden-import=PySide6.QtSvg ^
    --hidden-import=cv2 ^
    --hidden-import=numpy ^
    --hidden-import=httpx ^
    --hidden-import=psutil ^
    --hidden-import=pyvirtualcam ^
    --hidden-import=pygrabber.dshow_graph ^
    --hidden-import=comtypes ^
    --collect-submodules=vozin ^
    "%ROOT_DIR%VozInCore.py"
if errorlevel 1 goto BUILD_FAIL

echo [3/4] Compilando VozInPonto (--onedir, modo GUI sem console)...
python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onedir ^
    --windowed ^
    --name VozInPonto ^
    --distpath "%OUT_DIR%" ^
    --workpath "%ROOT_DIR%build_tmp\ponto" ^
    --specpath "%ROOT_DIR%build_tmp" ^
    --hidden-import=PySide6.QtSvg ^
    --hidden-import=cv2 ^
    --hidden-import=numpy ^
    --hidden-import=mss ^
    --hidden-import=psutil ^
    --hidden-import=soundcard ^
    --hidden-import=pygrabber.dshow_graph ^
    --hidden-import=comtypes ^
    --collect-submodules=vozin ^
    "%ROOT_DIR%VozInPonto.py"
if errorlevel 1 goto BUILD_FAIL

goto COPY_PORTABLE_DATA

:BUILD_NUITKA
echo [1/4] Verificando Nuitka...
python -m nuitka --version >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando Nuitka...
    python -m pip install --upgrade nuitka ordered-set zstandard
)

echo [2/4] Compilando VozInCore (Nuitka --standalone)...
python -m nuitka ^
    --standalone ^
    --windows-console-mode=disable ^
    --enable-plugin=pyside6 ^
    --include-package=vozin ^
    --include-module=sgs_api_client ^
    --output-dir="%ROOT_DIR%build_tmp\nuitka_core" ^
    --output-filename=VozInCore.exe ^
    "%ROOT_DIR%VozInCore.py"
if errorlevel 1 goto BUILD_FAIL
xcopy /e /i /y "%ROOT_DIR%build_tmp\nuitka_core\VozInCore.dist" "%OUT_DIR%\VozInCore\" >nul

echo [3/4] Compilando VozInPonto (Nuitka --standalone)...
python -m nuitka ^
    --standalone ^
    --windows-console-mode=disable ^
    --enable-plugin=pyside6 ^
    --include-package=vozin ^
    --output-dir="%ROOT_DIR%build_tmp\nuitka_ponto" ^
    --output-filename=VozInPonto.exe ^
    "%ROOT_DIR%VozInPonto.py"
if errorlevel 1 goto BUILD_FAIL
xcopy /e /i /y "%ROOT_DIR%build_tmp\nuitka_ponto\VozInPonto.dist" "%OUT_DIR%\VozInPonto\" >nul

:COPY_PORTABLE_DATA
echo [4/4] Copiando configuracoes e midias portables (./config e ./assets)...
xcopy /e /i /y "%ROOT_DIR%config\*" "%OUT_DIR%\config\" >nul
xcopy /e /i /y "%ROOT_DIR%assets\*" "%OUT_DIR%\assets\" >nul

REM Atalhos .bat na raiz da pasta portable para abertura imediata
(
    echo @echo off
    echo start "" "%%~dp0VozInCore\VozInCore.exe"
) > "%OUT_DIR%\Iniciar_VozInCore.bat"

(
    echo @echo off
    echo start "" "%%~dp0VozInPonto\VozInPonto.exe"
) > "%OUT_DIR%\Iniciar_VozInPonto.bat"

echo.
echo ============================================================================
echo   BUILD PORTABLE CONCLUIDO COM SUCESSO!
echo   Pasta pronta para distribuicao:
echo     %OUT_DIR%
echo.
echo   Estrutura gerada:
echo     - VozInCore\VozInCore.exe
echo     - VozInPonto\VozInPonto.exe
echo     - config\core_config.json e ponto_config.json (compartilhados)
echo     - assets\mic_on.png, mic_off.png, selo_tcepe.png, cg1_bar.png, cg2_bar.png
echo ============================================================================
exit /b 0

:BUILD_FAIL
echo.
echo [ERRO] Falha durante a compilacao. Verifique as dependencias em requirements.txt.
exit /b 1
