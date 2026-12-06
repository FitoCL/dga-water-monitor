@echo off
setlocal enabledelayedexpansion
title DGA Water Monitor - Instalador y Lanzador Automatico
cd /d "%~dp0"

echo ============================================================
echo   DGA Water Monitor (FastAPI + Uvicorn ASGI)
echo   Verificando entorno e instalando dependencias...
echo ============================================================
echo.

:: 1. Verificar si Python esta instalado
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [!] Python no esta instalado o no se encuentra en el PATH.
    where winget >nul 2>&1
    if %errorlevel% equ 0 (
        echo [*] Intentando instalar Python 3.12 automaticamente con winget...
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        if %errorlevel% neq 0 (
            echo [X] No se pudo instalar Python automaticamente.
            echo     Descargalo desde https://www.python.org/downloads/ y marca "Add Python to PATH".
            pause
            exit /b 1
        )
        echo [OK] Python instalado. Por favor cierra esta ventana y vuelve a ejecutar el .bat.
        pause
        exit /b 0
    ) else (
        echo [X] Instala Python 3.10+ desde https://www.python.org/downloads/
        echo     Asegurate de marcar la casilla "Add Python to PATH".
        start https://www.python.org/downloads/
        pause
        exit /b 1
    )
)

for /f "tokens=*" %%i in ('python --version') do set PY_VER=%%i
echo [OK] %PY_VER% detectado.

:: 2. Crear entorno virtual .venv si no existe
if not exist ".venv\Scripts\python.exe" (
    echo [*] Creando entorno virtual .venv...
    python -m venv .venv
    if %errorlevel% neq 0 (
        echo [X] Error al crear el entorno virtual.
        pause
        exit /b 1
    )
)

:: 3. Instalar o actualizar dependencias
echo [*] Verificando e instalando dependencias desde requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [X] Error instalando las dependencias de requirements.txt.
    pause
    exit /b 1
)

echo.
echo [OK] Entorno listo. Iniciando servidor FastAPI + Uvicorn en http://127.0.0.1:5000 ...
echo     (No cierres la ventana del servidor mientras uses la aplicacion)
echo.

:: 4. Lanzar navegador tras breve espera y arrancar servidor
start "" cmd /c "timeout /t 3 /nobreak >nul && start http://127.0.0.1:5000"
".venv\Scripts\python.exe" app.py

pause
