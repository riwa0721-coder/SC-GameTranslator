@echo off
rem 游戏语音实时翻译 —— 启动器
rem 依次尝试：项目自带 Python → PATH 里的 pythonw → Windows 自带的 py 启动器 → 普通 python
setlocal
cd /d "%~dp0"

set "APP=%~dp0game_speech_translate.pyw"

if not exist "%APP%" (
    echo [错误] 找不到 game_speech_translate.pyw
    echo        请确认压缩包已完整解压，且本文件与程序在同一目录。
    pause
    exit /b 1
)

rem 依赖没装时给个明确提示，比抛一堆 ImportError 友好
if not exist "%~dp0libs" (
    echo [提示] 还没安装依赖，请先双击「安装依赖.bat」。
    pause
    exit /b 1
)

rem 1) 项目自带的便携 Python
if exist "%~dp0python\pythonw.exe" (
    start "" "%~dp0python\pythonw.exe" "%APP%"
    exit /b 0
)

rem 2) PATH 里的 pythonw.exe（装了官方 Python 并勾选 Add to PATH 就有）
for %%P in (pythonw.exe) do if not "%%~$PATH:P"=="" (
    start "" "%%~$PATH:P" "%APP%"
    exit /b 0
)

rem 3) Windows 自带的 py 启动器
where pyw.exe >nul 2>nul
if not errorlevel 1 (
    start "" pyw.exe -3 "%APP%"
    exit /b 0
)

rem 4) 实在没有 pythonw，用 python —— 会多一个控制台窗口，但程序能跑
for %%P in (python.exe) do if not "%%~$PATH:P"=="" (
    echo [提示] 没找到 pythonw.exe，改用 python.exe 启动，会多一个控制台窗口。
    start "" "%%~$PATH:P" "%APP%"
    exit /b 0
)

echo [错误] 没找到 Python。
echo        请到 https://www.python.org/downloads/ 安装 Python 3.10 或更高版本，
echo        安装时务必勾选 "Add python.exe to PATH"。
pause
exit /b 1
