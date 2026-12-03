@echo off
setlocal
cd /d "%~dp0"

rem Escolhe o Python: primeiro o launcher "py", depois "python", depois a copia portatil (pasta runtime)
set "PY="
set "PYW="
where py >nul 2>nul && set "PY=py -3"
where pyw >nul 2>nul && set "PYW=pyw -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PYW where pythonw >nul 2>nul && set "PYW=pythonw"
if not defined PY if exist "%~dp0runtime\python.exe" goto useportable
if not defined PY goto nopython
if not defined PYW set "PYW=%PY%"
goto check

:useportable
set PY="%~dp0runtime\python.exe"
set PYW="%~dp0runtime\pythonw.exe"

:check
rem Instala o que faltar usando o MESMO Python que vai rodar o mixer
%PY% -m fbtmeeter.check >nul 2>nul
if not errorlevel 1 goto run
echo Instalando/atualizando as bibliotecas necessarias, aguarde...
%PY% -m pip install --upgrade --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto pipfail

:run
rem pythonw = sem janela de console; o programa fica rodando e este terminal fecha
start "" %PYW% FBTMeeter.pyw %*
exit /b 0

:nopython
echo Python nao encontrado. Baixando uma copia portatil do Python (cerca de 30 MB) para a pasta "runtime".
echo Isso so acontece uma vez e nao mexe no resto do seu computador. Aguarde...
set "RT=%~dp0runtime"
if not exist "%RT%" mkdir "%RT%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip' -OutFile '%RT%\py.zip'; Expand-Archive -Force '%RT%\py.zip' '%RT%'; Remove-Item '%RT%\py.zip'"
if errorlevel 1 goto dlfail
if not exist "%RT%\python.exe" goto dlfail
rem a copia embutida precisa habilitar site-packages e enxergar a pasta do programa
powershell -NoProfile -ExecutionPolicy Bypass -Command "$f=Get-ChildItem '%RT%\python*._pth' | Select-Object -First 1; $t=(Get-Content $f.FullName) -replace '^#\s*import site','import site'; $t + '..' | Set-Content $f.FullName"
if errorlevel 1 goto dlfail
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing 'https://bootstrap.pypa.io/get-pip.py' -OutFile '%RT%\get-pip.py'"
if errorlevel 1 goto dlfail
"%RT%\python.exe" "%RT%\get-pip.py" --no-warn-script-location
if errorlevel 1 goto dlfail
goto useportable

:dlfail
echo.
echo Nao foi possivel baixar/preparar o Python portatil. Verifique a internet.
echo Alternativa: instale o Python 3.10 ou mais novo em https://www.python.org/downloads/
echo marcando "Add python.exe to PATH", e abra este arquivo de novo.
rd /s /q "%RT%" >nul 2>nul
pause
exit /b 1

:pipfail
echo.
echo Nao foi possivel instalar as bibliotecas. Verifique a internet e tente de novo.
echo Comando manual: %PY% -m pip install --upgrade -r requirements.txt
pause
exit /b 1
