@echo off
cd /d "%~dp0"
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY set "PY=python"
echo Diagnostico de audio do FBT Meeter (mande este texto se precisar de ajuda)
echo.
%PY% -m fbtmeeter --diagnostico
echo.
pause
