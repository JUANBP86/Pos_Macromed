@echo off
title Bonita POS — Servidor
color 0A
cls

echo.
echo  =============================================
echo    BONITA POS - Sistema de Punto de Venta
echo  =============================================
echo.

:: Ir a la carpeta del proyecto
cd /d "%~dp0"

:: Verificar que Python este disponible
"C:\Users\JUAN\AppData\Local\Programs\Python\Python313\python.exe" --version >nul 2>&1
if errorlevel 1 (
    color 0C
    echo  [ERROR] Python no encontrado.
    echo  Verifica la instalacion de Python.
    pause
    exit /b 1
)

:: Instalar dependencias si faltan
echo  [1/3] Verificando dependencias...
"C:\Users\JUAN\AppData\Local\Programs\Python\Python313\python.exe" -m pip install -r requirements.txt -q
if errorlevel 1 (
    color 0C
    echo  [ERROR] No se pudieron instalar las dependencias.
    pause
    exit /b 1
)
echo  [OK] Dependencias listas.
echo.

:: Mostrar IP local para acceso desde otros dispositivos
echo  [2/3] Detectando red local...
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /i "IPv4"') do (
    set IP=%%a
)
set IP=%IP: =%
echo  [OK] IP local: %IP%
echo.

:: Iniciar servidor
echo  [3/3] Iniciando servidor Flask...
echo.
echo  =============================================
echo   POS disponible en:
echo     http://localhost:5050
echo     http://%IP%:5050
echo.
echo   Backoffice admin en:
echo     http://localhost:5050/admin
echo.
echo   Presiona CTRL+C para detener el servidor
echo  =============================================
echo.

"C:\Users\JUAN\AppData\Local\Programs\Python\Python313\python.exe" main.py

:: Si el servidor se cierra con error
if errorlevel 1 (
    color 0C
    echo.
    echo  [ERROR] El servidor se cerro inesperadamente.
    echo  Revisa los mensajes de error anteriores.
)

pause
