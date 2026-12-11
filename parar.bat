@echo off
rem Para o PControl que estiver rodando em segundo plano (supervisor e servidor).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\parar.ps1"
