@echo off
rem Usage: run.bat ^<1-4^>
rem Each person runs only his own shard. Re-run the same command to resume.
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "ID=%~1"
if "%ID%"=="" goto usage
if "%ID%"=="1" goto ok
if "%ID%"=="2" goto ok
if "%ID%"=="3" goto ok
if "%ID%"=="4" goto ok
goto usage

:usage
echo Usage: run.bat ^<1-4^>    e.g. run.bat 1
exit /b 1

:ok
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] virtualenv .venv not found. Please run first:
  echo   python -m venv .venv
  echo   .venv\Scripts\pip install -r requirements.txt
  exit /b 1
)

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

.venv\Scripts\python.exe -m scrapy crawl amazon_product ^
  -a asins_file=asins/asins_p%ID%.txt ^
  -s JOBDIR=jobs/p%ID% ^
  -s CONCURRENT_REQUESTS=16 ^
  -s CONCURRENT_REQUESTS_PER_DOMAIN=16 ^
  -s DOWNLOAD_DELAY=0.4 ^
  -s AUTOTHROTTLE_TARGET_CONCURRENCY=12 ^
  -o data/full/product/products_p%ID%.jsonl
