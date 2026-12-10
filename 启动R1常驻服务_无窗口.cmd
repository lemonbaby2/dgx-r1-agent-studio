@echo off
chcp 936 >nul
rem ============================================================
rem  DGX R1 Agent Studio - 无窗口常驻服务（远程调用推荐）
rem  放进「启动」目录即可开机自启；也可双击随时启动
rem  服务地址：http://127.0.0.1:18600/
rem ============================================================

set "PYW=C:\Users\lzp\AppData\Local\Programs\Python\Python313\pythonw.exe"
set "APP=E:\实时宁波sop\10_工程与发布\DGX-R1-Agent-Studio-20261107\源码\serve_headless.py"

rem 已在跑就不重复启动
netstat -ano | findstr ":18600" | findstr LISTENING >nul
if not errorlevel 1 exit /b 0

start "" "%PYW%" "%APP%"
exit /b 0
