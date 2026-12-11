@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title PControl - configurar

echo.
echo  ==============================
echo   PControl - configuracao
echo  ==============================
echo.

rem O .venv guarda o caminho do Python de quem o criou: copiado de outro PC (ou depois de
rem reinstalar o Python) ele existe mas nao roda. Por isso o teste e rodar, nao so existir.
set "VENV_OK="
if exist ".venv\Scripts\python.exe" ".venv\Scripts\python.exe" -c "import sys" >nul 2>&1 && set "VENV_OK=1"
if defined VENV_OK (
  echo [1/5] Ambiente Python ok.
) else (
  if exist ".venv" (
    echo [1/5] O ambiente Python esta quebrado ^(criado em outro PC ou com outro Python^). Recriando...
    rmdir /s /q ".venv"
  ) else (
    echo [1/5] Criando o ambiente Python...
  )
  py -3 -m venv .venv >nul 2>&1 || python -m venv .venv || (echo Instale o Python 3.11+ em python.org e rode de novo. & pause & exit /b 1)
)

echo [2/5] Instalando dependencias...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || (echo Falhou ao instalar. & pause & exit /b 1)
if not exist "dist\PControl.apk" (
  echo       Baixando o app Android da pagina de Releases...
  powershell -NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol = 'Tls12'; New-Item -ItemType Directory -Force dist | Out-Null; try { Invoke-WebRequest 'https://github.com/hugosantanadev/Pcontrol/releases/latest/download/PControl.apk' -OutFile 'dist\PControl.apk' -UseBasicParsing } catch { Write-Host '      Nao consegui baixar o APK. Pegue em github.com/hugosantanadev/Pcontrol/releases' }"
)

echo [3/5] Senha de acesso
".venv\Scripts\python.exe" server.py --senha || (pause & exit /b 1)

echo [4/5] Abrir junto com o Windows
powershell -NoProfile -ExecutionPolicy Bypass -File "tools\startup.ps1"

echo [5/5] Liberando no Firewall (o Windows vai pedir permissao de administrador)...
powershell -NoProfile -Command "Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','\"%~dp0tools\firewall.ps1\"'"

echo.
echo Iniciando o PControl...
call "%~dp0parar.bat" >nul 2>&1
start "" ".venv\Scripts\pythonw.exe" "%~dp0server.py"
timeout /t 3 >nul
start "" "http://localhost:8765/conectar"
echo.
echo Pronto! Escaneie o QR code que abriu no navegador com o celular.
echo.
pause
