@echo off
setlocal
cd /d "%~dp0"
if not exist venv\Scripts\activate.bat (
    echo Virtual environment not found. Run setup.bat first.
    pause
    exit /b 1
)
call venv\Scripts\activate.bat
rem Scheduled jobs (SLA check every 5 min, emails, clean-up) in their own minimised window.
start "Titas Gas Ticketing - scheduled jobs" /min "%CD%\venv\Scripts\python.exe" manage.py run_jobs
echo Starting server at http://127.0.0.1:8000/  (Ctrl+C to stop)
python manage.py runserver 127.0.0.1:8000
pause
