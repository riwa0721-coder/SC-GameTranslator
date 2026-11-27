@echo off
rem SC-GameTranslator —— 启动器
rem 首次运行自动安装依赖（优先国内镜像），之后直接启动。
rem 参数：
rem   启动.bat --reinstall   强制重装依赖与 torch
rem   启动.bat --mirror=URL  指定 PyPI 源（例如内网镜像）
setlocal EnableExtensions
cd /d "%~dp0"

set "APP=%~dp0SC-GameTranslator.pyw"
set "LIBS=%~dp0libs"
set "REQ=%~dp0requirements.txt"

rem ---- 默认镜像顺序：清华 → 阿里云 → USTC → 官方 ----
rem 国内直连 pypi.org 常见是几十 KB/s 甚至超时，先走国内镜像能快 30~60 倍
set "MIRRORS=https://pypi.tuna.tsinghua.edu.cn/simple https://mirrors.aliyun.com/pypi/simple https://mirrors.ustc.edu.cn/pypi/simple https://pypi.org/simple"

rem 参数：--reinstall / --repair 强制重装；--mirror=URL 或 --mirror URL 指定源
set "FORCE="
if /i "%~1"=="--reinstall" set "FORCE=1"
if /i "%~2"=="--reinstall" set "FORCE=1"
if /i "%~1"=="--repair" set "FORCE=1"
if /i "%~2"=="--repair" set "FORCE=1"
rem 写法一：--mirror URL（两个参数）
if /i "%~1"=="--mirror" if not "%~2"=="" set "MIRRORS=%~2"
if /i "%~2"=="--mirror" if not "%~3"=="" set "MIRRORS=%~3"
rem 写法二：--mirror=URL（cmd 有时会把等号拆成两个参数，这里按 = 切分后匹配，两种都能认）
for /f "tokens=1,* delims==" %%a in ("%~1") do if /i "%%a"=="--mirror" if not "%%b"=="" set "MIRRORS=%%b"
for /f "tokens=1,* delims==" %%a in ("%~2") do if /i "%%a"=="--mirror" if not "%%b"=="" set "MIRRORS=%%b"

if not exist "%APP%" (
    echo [错误] 找不到 SC-GameTranslator.pyw
    echo        请确认压缩包已完整解压，且本文件与程序在同一目录。
    pause
    exit /b 1
)
if not exist "%REQ%" (
    echo [错误] 找不到 requirements.txt，依赖清单缺失，无法自动安装依赖。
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

rem ---- 2) 依赖检查：缺核心包才装（torch 单独判断，属于可选组件）----
set "NEED_INSTALL="
if not exist "%LIBS%\faster_whisper" set "NEED_INSTALL=1"
if not exist "%LIBS%\onnxruntime" set "NEED_INSTALL=1"
if not exist "%LIBS%\numpy" set "NEED_INSTALL=1"
if defined FORCE set "NEED_INSTALL=1"

if defined NEED_INSTALL (
    echo ============================================================
    echo   首次运行：安装依赖，下载约 400MB、解压后约 1.2GB，只装一次
    echo   依赖装进本目录的 libs\ ，不会改动系统的 Python 环境
    echo   大陆网络会自动走清华/阿里云镜像，装不动会换下一个源
    echo   安装期间请不要关闭这个窗口
    echo ============================================================
    echo.
    if not exist "%LIBS%" mkdir "%LIBS%"

    set "INSTALL_OK="
    for %%M in (%MIRRORS%) do (
        if not defined INSTALL_OK (
            echo [依赖] 尝试源 %%M
            "%PY%" %PYARG% -m pip install -r "%REQ%" --target "%LIBS%" -i %%M --timeout 20 --retries 1 --disable-pip-version-check
            if not errorlevel 1 set "INSTALL_OK=1"
        )
    )
    if not defined INSTALL_OK goto install_failed

    if not exist "%LIBS%\faster_whisper" goto install_failed
    echo.
    echo 依赖安装完成。
    echo.
)

rem ---- 3) torch：可选组件，装不上也继续启动 ----
if not exist "%LIBS%\torch" (
    echo [可选] 安装 torch（下载约 105MB，解压后约 500MB；Qwen3-ASR 本地模型需要）
    set "TORCH_OK="
    for %%M in (%MIRRORS%) do (
        if not defined TORCH_OK (
            "%PY%" %PYARG% -m pip install torch --target "%LIBS%" -i %%M --timeout 20 --retries 1 --disable-pip-version-check
            if not errorlevel 1 set "TORCH_OK=1"
        )
    )
    if not defined TORCH_OK (
        echo.
        echo [提示] torch 没装上，程序仍可正常启动：
        echo        whisper 识别、NLLB/Argos/llama.cpp 翻译都不依赖 torch，
        echo        只有「Qwen3-ASR 本地模型」和部分 torch 显卡加速用不了。
        echo        以后想补装：启动.bat --reinstall
        echo.
    )
)

rem ---- 4) 启动：有 pythonw 就不带黑窗口 ----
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
echo    1. 网络问题 —— 试试挂代理，或用 启动.bat --mirror=你的源
echo    2. 磁盘空间不足 —— libs\ 需要约 2GB 可用空间
echo    3. Python 版本太旧 —— 需要 3.10 或更高
echo.
echo 处理好后重新双击「启动.bat」即可，已经装好的部分不会重装。
echo 想看看到底哪一步失败，可在本窗口往上翻 pip 的报错。
pause
exit /b 1
