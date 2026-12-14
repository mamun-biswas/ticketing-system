@echo off
setlocal
rem Registers the scheduled jobs in Windows Task Scheduler (Phase 10). Run once from an Administrator command prompt
rem in the project folder:   scripts\register_tasks.bat          (jobs only)
rem                          scripts\register_tasks.bat server   (jobs + start the server when the computer starts)
rem Tasks are created under "TitasGasTicketing\" and run as SYSTEM; remove them with scripts\register_tasks.bat remove
cd /d "%~dp0.."
set "ROOT=%CD%"
set "PY=%ROOT%\venv\Scripts\python.exe"
set "M=%ROOT%\manage.py"
if not exist "%PY%" ( echo venv not found - run setup.bat first. & exit /b 1 )

if /I "%1"=="remove" (
    for %%T in (check_sla send_pending_notifications purge_notifications backup server) do schtasks /Delete /TN "TitasGasTicketing\%%T" /F >nul 2>nul
    echo Scheduled tasks removed.
    exit /b 0
)

schtasks /Create /F /RU SYSTEM /TN "TitasGasTicketing\check_sla" /SC MINUTE /MO 5 /TR "\"%PY%\" \"%M%\" check_sla"
schtasks /Create /F /RU SYSTEM /TN "TitasGasTicketing\send_pending_notifications" /SC MINUTE /MO 10 /TR "\"%PY%\" \"%M%\" send_pending_notifications"
schtasks /Create /F /RU SYSTEM /TN "TitasGasTicketing\purge_notifications" /SC DAILY /ST 02:30 /TR "\"%PY%\" \"%M%\" purge_notifications"
schtasks /Create /F /RU SYSTEM /TN "TitasGasTicketing\backup" /SC DAILY /ST 01:30 /TR "\"%PY%\" \"%M%\" backup"
if /I "%1"=="server" (
    schtasks /Create /F /RU SYSTEM /TN "TitasGasTicketing\server" /SC ONSTART /TR "\"%PY%\" \"%M%\" serve"
    echo The server will start automatically when the computer starts. Run collectstatic after every update.
)
echo Done. Check them in Task Scheduler, and on the System status page after a few minutes.
