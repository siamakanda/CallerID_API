@echo off
REM CallerID_API launcher (Windows). Must run with a single worker.
cd /d "%~dp0"
python -m callerid.app
