@echo off
setlocal
cd /d "%~dp0"
rem Production start (Phase 10): Waitress server, DEBUG off, static files collected.
rem Configure .env first:  venv\Scripts\python scripts\init_env.py --production   (see docs\DEPLOYMENT.md)
if not exist venv\Scripts\activate.bat (
    echo Virtual environment not found. Run setup.bat first.
    pause
    exit /b 1
)
call venv\Scripts\activate.bat
echo Applying database migrations...
python manage.py migrate --noinput
if errorlevel 1 ( echo Migration failed. & pause & exit /b 1 )
echo Collecting static files...
python manage.py collectstatic --noinput
if errorlevel 1 ( echo collectstatic failed. & pause & exit /b 1 )
rem Scheduled jobs incl. the daily backup in their own minimised window (safe together with Task Scheduler:
rem a job that already ran recently is skipped).
start "Titas Gas Ticketing - scheduled jobs" /min "%CD%\venv\Scripts\python.exe" manage.py run_jobs --backup
python manage.py system_status
python manage.py serve
pause
