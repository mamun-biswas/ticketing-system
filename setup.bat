@echo off
setlocal
cd /d "%~dp0"
echo === Ticketing ^& Vendor Management System - setup ===

where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install Python 3.10+ from python.org and tick "Add Python to PATH".
    pause
    exit /b 1
)

if not exist venv (
    echo Creating virtual environment...
    python -m venv venv
    if errorlevel 1 ( echo Failed to create venv. & pause & exit /b 1 )
)
call venv\Scripts\activate.bat

echo Installing requirements...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 ( echo Package installation failed. & pause & exit /b 1 )

python scripts\init_env.py
echo Applying database migrations...
python manage.py migrate
if errorlevel 1 ( echo Migration failed. & pause & exit /b 1 )
python manage.py check
if errorlevel 1 ( echo System check failed. & pause & exit /b 1 )

echo.
echo Setup complete.
echo Next: create an administrator with   venv\Scripts\python manage.py createsuperuser
echo Then run run.bat
pause
