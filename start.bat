@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" start.py %*
) else (
  where py >nul 2>nul
  if errorlevel 1 (
    python start.py %*
  ) else (
    py -3 start.py %*
  )
)
set "status=%errorlevel%"
popd
if not "%status%"=="0" pause
exit /b %status%
