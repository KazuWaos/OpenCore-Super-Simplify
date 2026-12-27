@echo off
setlocal EnableExtensions
cd /d "%~dp0"

call :find_python
if defined PY goto :run

echo Python 3 con Tkinter no encontrado. Se descargara e instalara automaticamente...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Scripts\install_python_windows.ps1"
if errorlevel 1 (
    echo.
    echo No se pudo descargar o instalar Python automaticamente.
    echo Puedes instalarlo manualmente desde https://www.python.org/downloads/
    pause
    exit /b 1
)

call :find_python
if not defined PY (
    echo.
    echo Python se instalo pero no se pudo encontrar un Python con Tkinter.
    echo Instalalo manualmente desde https://www.python.org/downloads/
    pause
    exit /b 1
)

:run
"%PY%" "OpCore-Simplify-GUI.py" %*
if errorlevel 1 (
    echo.
    echo Ocurrio un error al ejecutar la GUI.
    pause
)
exit /b 0

:find_python
set "PY="
for /f "delims=" %%P in ('where python 2^>nul') do (
    call :try_python "%%P"
    if defined PY goto :eof
)
for /f "usebackq delims=" %%P in (`py -3 -c "import sys; sys.stdout.write(sys.executable)" 2^>nul`) do (
    call :try_python "%%P"
    if defined PY goto :eof
)
for %%V in (314 313 312 311 310) do (
    call :try_python "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
    if defined PY goto :eof
    call :try_python "%ProgramFiles%\Python%%V\python.exe"
    if defined PY goto :eof
)
goto :eof

:try_python
if defined PY goto :eof
if "%~1"=="" goto :eof
if not exist "%~1" goto :eof
"%~1" -c "import tkinter" >nul 2>&1
if not errorlevel 1 set "PY=%~1"
goto :eof
