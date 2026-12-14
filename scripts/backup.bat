@echo off
rem Manual backup (Phase 10): database + uploaded files into the backups folder. Safe while the server runs.
cd /d "%~dp0.."
venv\Scripts\python.exe manage.py backup %*
pause
