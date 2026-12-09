@echo off
REM CallerID_API launcher (Windows). Must run with a single worker.
cd /d "%~dp0"
REM Local development convenience: allow a project-root .env. Never set this in production.
if "%CID_LOAD_DOTENV%"=="" set CID_LOAD_DOTENV=1
python -m callerid.app
