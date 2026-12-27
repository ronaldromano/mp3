@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem La ventana del programa se abre sin dejar la consola negra detras.
wscript //nologo "%~dp0abrir.vbs"
exit /b 0
