@echo off
REM 直接以源码方式运行（不编译），用于调试或临时使用
cd /d "%~dp0"
python Text_Manager.py
if errorlevel 1 pause
