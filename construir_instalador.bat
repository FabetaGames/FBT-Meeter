@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
echo ============================================
echo  FBT Meeter - gerar instalador para Windows
echo ============================================

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python nao encontrado. Instale o Python 3.10+ em python.org marcando "Add python.exe to PATH".
  pause & exit /b 1
)

echo.
echo [1/4] Instalando dependencias de construcao...
%PY% -m pip install --disable-pip-version-check -r requirements-build.txt
if errorlevel 1 ( echo Falha ao instalar dependencias. & pause & exit /b 1 )

echo.
echo [2/4] Gerando o aplicativo (PyInstaller, alguns minutos)...
%PY% -m PyInstaller --noconfirm fbtmeeter.spec
if errorlevel 1 ( echo Falha no PyInstaller. & pause & exit /b 1 )

echo.
echo [3/4] Criando versao portatil...
if not exist dist_installer mkdir dist_installer
powershell -NoProfile -Command "Compress-Archive -Force -Path 'dist\FBTMeeter\*' -DestinationPath 'dist_installer\FBTMeeter-portatil.zip'"

echo.
echo [4/4] Criando o instalador (Inno Setup)...
set "ISCC="
for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%P set "ISCC=%%~P"
if not defined ISCC (
  echo Inno Setup 6 nao encontrado.
  choice /m "Instalar agora pelo winget"
  if not errorlevel 2 (
    winget install --id JRSoftware.InnoSetup -e --accept-package-agreements --accept-source-agreements
    for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%P set "ISCC=%%~P"
  )
)
if not defined ISCC (
  echo.
  echo Sem o Inno Setup nao da para criar o instalador, mas a versao portatil ficou pronta:
  echo   dist_installer\FBTMeeter-portatil.zip
  pause & exit /b 0
)
for /f %%V in ('%PY% -c "import fbtmeeter;print(fbtmeeter.__version__)"') do set "VER=%%V"
"%ISCC%" /DMyAppVersion=%VER% installer\fbtmeeter.iss
if errorlevel 1 ( echo Falha no Inno Setup. & pause & exit /b 1 )

echo.
echo Pronto! Arquivos em dist_installer\
dir /b dist_installer
pause
