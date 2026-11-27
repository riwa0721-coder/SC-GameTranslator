@echo off
rem 游戏语音实时翻译 —— 启动器
rem 首次运行会自动把依赖装进 libs\（约 600MB，只装一次），之后直接启动。
rem 想强制重装依赖：启动.bat --reinstall
setlocal EnableExtensions
cd /d "%~dp0"

set "APP=%~dp0game_speech_translate.pyw"
set "LIBS=%~dp0libs"
set "REQ=%~dp0requirements.txt"

if not exist "%APP%" (
    echo [错误] 找不到 game_speech_translate.pyw
    echo        请确认压缩包已完整解压，且本文件与程序在同一目录。
    pause
    exit /b 1
)

rem ---- 1) 找 Python：优先 PATH 里的 python.exe，其次 Windows 自带的 py 启动器 ----
set "PY="
set "PYW="
set "PYARG="
set "PYDIR="
for %%P in (python.exe) do if not "%%~$PATH:P"=="" (
    set "PY=%%~$PATH:P"
    set "PYDIR=%%~dp$PATH:P"
)
if defined PYDIR if exist "%PYDIR%pythonw.exe" set "PYW=%PYDIR%pythonw.exe"

if not defined PY (
    where py.exe >nul 2>nul
    if not errorlevel 1 (
        set "PY=py"
        set "PYW=pyw"
        set "PYARG=-3"
    )
)

if not defined PY (
    echo [错误] 没找到 Python。
    echo        请到 https://www.python.org/downloads/ 安装 Python 3.10 或更高版本。
    echo        安装时建议勾选 "Add python.exe to PATH"；没勾也能用，本脚本会退回 py 启动器。
    pause
    exit /b 1
)

rem ---- 2) 依赖检查：libs 里缺关键包就自动安装 ----
set "NEED_INSTALL="
if /i "%~1"=="--reinstall" set "NEED_INSTALL=1"
if not exist "%LIBS%\torch" set "NEED_INSTALL=1"
if not exist "%LIBS%\faster_whisper" set "NEED_INSTALL=1"
if not exist "%LIBS%\onnxruntime" set "NEED_INSTALL=1"

if defined NEED_INSTALL (
    echo ============================================================
    echo   首次运行：安装依赖，约 600MB，只装一次
    echo   依赖装进本目录的 libs\ ，不会改动系统的 Python 环境
    echo   安装期间请不要关闭这个窗口
    echo ============================================================
    echo.
    if not exist "%LIBS%" mkdir "%LIBS%"

    echo [1/2] 安装程序依赖 ...
    "%PY%" %PYARG% -m pip install -r "%REQ%" --target "%LIBS%" --disable-pip-version-check
    if errorlevel 1 goto install_failed

    echo.
    echo [2/2] 安装 torch（CPU 版）...
    echo       想用 NVIDIA 显卡加速，见 README 的「显卡加速」一节
    "%PY%" %PYARG% -m pip install torch --index-url https://download.pytorch.org/whl/cpu --target "%LIBS%" --disable-pip-version-check
    if errorlevel 1 goto install_failed

    if not exist "%LIBS%\torch" goto install_failed
    echo.
    echo 依赖安装完成。
    echo.
)

rem ---- 3) 启动：有 pythonw 就不带黑窗口 ----
if defined PYW (
    start "" "%PYW%" %PYARG% "%APP%"
) else (
    echo [提示] 没找到 pythonw.exe，改用 python.exe 启动，会保留一个控制台窗口。
    start "" "%PY%" %PYARG% "%APP%"
)
exit /b 0

:install_failed
echo.
echo [错误] 依赖安装失败，常见原因：
echo    1. 网络连不上 PyPI —— 换源或挂代理后重试
echo    2. 磁盘空间不足 —— libs\ 需要约 1GB
echo    3. Python 版本太旧 —— 需要 3.10 或更高
echo.
echo 处理好后重新双击「启动.bat」即可，已经装好的部分不会重装。
pause
exit /b 1
