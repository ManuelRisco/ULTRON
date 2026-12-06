@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1

echo ==========================================
echo   Iniciando Ultron AI Discord Bot
echo ==========================================

echo [1/3] Verificando servicio de Ollama en http://localhost:11434 ...
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_KV_CACHE_TYPE=q8_0
set OLLAMA_KEEP_ALIVE=3m
set OLLAMA_MAX_LOADED_MODELS=2
set OLLAMA_NUM_PARALLEL=1
curl -s -f http://localhost:11434/api/version >nul 2>&1
if not errorlevel 1 goto ollama_already_running

echo Ollama no responde. Iniciando ollama serve en segundo plano...
start "Ollama Server" /min ollama serve
set tries=0

:wait_ollama
set /a tries+=1
timeout /t 2 /nobreak >nul
curl -s -f http://localhost:11434/api/version >nul 2>&1
if not errorlevel 1 goto ollama_ok
if %tries% GEQ 15 goto ollama_fail
goto wait_ollama

:ollama_already_running
echo AVISO: Ollama ya estaba abierto en segundo plano antes de start.bat.
echo        Si no configuraste OLLAMA_FLASH_ATTENTION=1 y OLLAMA_KV_CACHE_TYPE=q8_0 en variables de usuario de Windows, reinicia Ollama desde la bandeja o ejecutalo con start.bat.
goto ollama_ok

:ollama_fail
echo ERROR: Ollama no respondio despues de esperar 30 segundos.
pause
exit /b 1

:ollama_ok
echo Ollama activo.

if not exist ".venv\Scripts\activate.bat" (
    echo ERROR: No se encontro el entorno virtual .venv\Scripts\activate.bat
    pause
    exit /b 1
)

echo [2/3] Activando entorno virtual .venv ...
call ".venv\Scripts\activate.bat"

echo [3/3] Ejecutando bot.py ...
python bot.py

echo.
echo El bot se detuvo (codigo %errorlevel%).
pause
