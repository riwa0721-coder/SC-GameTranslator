@echo off
rem SC-GameTranslator —— 启动器
rem 首次运行自动安装依赖（优先国内镜像），之后直接启动。
rem
rem 参数：
rem   启动.bat --reinstall   强制重装依赖与 torch
rem   启动.bat --repair      同 --reinstall
rem   启动.bat --check       只检查环境（Python 版本、依赖是否齐），不安装、不启动
rem   启动.bat --mirror=URL  指定 PyPI 源（例如内网镜像），也支持 --mirror URL
setlocal EnableExtensions
cd /d "%~dp0"

set "APP=%~dp0SC-GameTranslator.pyw"
set "LIBS=%~dp0libs"
set "REQ=%~dp0requirements.txt"
set "STAMP=%LIBS%\.pystamp"

rem ---- 默认镜像顺序：清华 → 阿里云 → USTC → 官方 ----
rem 国内直连 pypi.org 常见是几十 KB/s 甚至超时，先走国内镜像能快 30~60 倍
set "MIRRORS=https://pypi.tuna.tsinghua.edu.cn/simple https://mirrors.aliyun.com/pypi/simple https://mirrors.ustc.edu.cn/pypi/simple https://pypi.org/simple"

rem ---- 参数：--reinstall / --repair 强制重装；--check 只检查；--mirror=URL 指定源 ----
set "FORCE="
set "CHECK="
if /i "%~1"=="--reinstall" set "FORCE=1"
if /i "%~2"=="--reinstall" set "FORCE=1"
if /i "%~1"=="--repair" set "FORCE=1"
if /i "%~2"=="--repair" set "FORCE=1"
if /i "%~1"=="--check" set "CHECK=1"
if /i "%~2"=="--check" set "CHECK=1"
if /i "%~3"=="--check" set "CHECK=1"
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
    echo        请到 https://www.python.org/downloads/ 安装 Python 3.13（3.12 - 3.14 都可以）。
    echo        安装时建议勾选 "Add python.exe to PATH"；没勾也能用，本脚本会退回 py 启动器。
    pause
    exit /b 1
)

rem ---- 1.5) Python 版本：本项目只支持 3.12 - 3.14（推荐 3.13）----
rem   3.11 及更低：numpy 2.5.5 / av 19 要求 3.12+，装不上；
rem   3.15 及更高：onnxruntime 1.32.0 只发布到 Python 3.14 的轮子，而 faster-whisper、
rem                 minisbd 又都依赖它，pip 必然报 “没有匹配的版本”，换镜像也没用。
set "PYVER_OK="
"%PY%" %PYARG% -c "import sys;raise SystemExit(0 if 312<=sys.version_info[0]*100+sys.version_info[1]<=314 else 1)" >nul 2>nul
if not errorlevel 1 set "PYVER_OK=1"

rem 当前版本不合适时，用 py 启动器挑一个受支持的版本（越新越好）
if not defined PYVER_OK (
    echo [依赖] 当前 Python 不在 3.12 - 3.14，正在查找其它已安装的版本…
    for %%V in (3.14 3.13 3.12) do (
        if not defined PYVER_OK (
            py -%%V -c "import sys" >nul 2>nul
            if not errorlevel 1 (
                set "PY=py"
                set "PYARG=-%%V"
                set "PYW=pyw"
                set "PYVER_OK=1"
            )
        )
    )
)

if not defined PYVER_OK (
    "%PY%" %PYARG% -c "import sys;raise SystemExit(0 if sys.version_info[0]*100+sys.version_info[1]>=315 else 1)" >nul 2>nul
    if not errorlevel 1 (
        echo.
        echo [错误] 当前 Python 太新，依赖装不上。问题不在镜像，换源也没用。
        echo        本项目用的 onnxruntime 1.32.0 只发布到 Python 3.14 的轮子，
        echo        而 faster-whisper、minisbd 都依赖它，所以 pip 会报：
        echo          Could not find a version that satisfies the requirement onnxruntime==1.32.0
        echo.
        echo        解决办法：装一个 Python 3.12 - 3.14（推荐 3.13）再运行本脚本：
        echo          winget install -e --id Python.Python.3.13
        echo          或到 https://www.python.org/downloads/ 下载 3.13.x，安装时勾选 Add python.exe to PATH
        echo        装好后重新双击「启动.bat」，脚本会自动改用 3.13 并重装 libs\。
        echo.
    ) else (
        echo.
        echo [错误] Python 版本太旧：本项目要求 3.12 - 3.14（推荐 3.13）。
        echo        numpy 2.5.5、av 19 都需要 Python 3.12 以上。
        echo        请到 https://www.python.org/downloads/ 装 3.13.x 后重试。
        echo.
    )
    pause
    exit /b 1
)

rem ---- 2) 依赖检查：缺核心包、或 libs\ 不是当前 Python 版本装的，才需要装 ----
rem 换过 Python 版本后，libs\ 里的 .pyd 是旧 ABI 的，必须重装，否则一启动就报 ImportError。
set "NEED_INSTALL="
set "VER_MATCH="
if not exist "%LIBS%\faster_whisper" set "NEED_INSTALL=1"
if not exist "%LIBS%\numpy" set "NEED_INSTALL=1"
if defined FORCE set "NEED_INSTALL=1"
if exist "%STAMP%" (
    "%PY%" %PYARG% -c "import pathlib,sys;s=pathlib.Path(r'%STAMP%');raise SystemExit(0 if s.read_text(encoding='utf-8-sig').strip()==str(sys.version_info[0])+'.'+str(sys.version_info[1]) else 1)" >nul 2>nul
    if not errorlevel 1 set "VER_MATCH=1"
)
rem 老版本装的 libs\ 没有 .pystamp：直接试导入，能导入就说明还是同一个 Python 版本，不必重装
if not defined VER_MATCH if exist "%LIBS%\faster_whisper" (
    call :probe_libs
    if not errorlevel 1 (
        call :write_stamp
        set "VER_MATCH=1"
    )
)
if not defined VER_MATCH set "NEED_INSTALL=1"

rem ---- 2.5) --check：只报环境，不安装、不启动 ----
if defined CHECK (
    echo ============================================================
    echo   环境检查（--check）：只看状态，不安装、不启动
    echo ============================================================
    "%PY%" %PYARG% --version
    echo   libs 目录：%LIBS%
    if defined NEED_INSTALL (
        echo   依赖状态：需要安装或重装
    ) else (
        echo   依赖状态：已就绪
    )
    if exist "%LIBS%\onnxruntime" (
        echo   onnxruntime：已安装，屏幕取词与语种识别可用
    ) else (
        echo   onnxruntime：未安装，屏幕取词会退回 Windows 自带 OCR
    )
    if exist "%LIBS%\torch" (
        echo   torch：已安装
    ) else (
        echo   torch：未安装，可选组件，只影响 Qwen3-ASR 本地模型
    )
    if defined FORCE echo   注意：带了 --reinstall，下次启动会强制重装依赖
    echo ============================================================
    exit /b 0
)

rem ---- 3) 安装依赖 ----
if defined NEED_INSTALL (
    echo ============================================================
    echo   安装依赖：下载约 400MB、解压后约 1.2GB，只装一次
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
    call :write_stamp
    echo.
    echo 依赖安装完成。
    echo.
)

rem ---- 4) torch：可选组件，装不上也继续启动 ----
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

rem ---- 5) 启动：有 pythonw 就不带黑窗口 ----
if defined PYW (
    start "" "%PYW%" %PYARG% "%APP%"
) else (
    echo [提示] 没找到 pythonw.exe，改用 python.exe 启动，会保留一个控制台窗口。
    start "" "%PY%" %PYARG% "%APP%"
)
exit /b 0

:write_stamp
rem 记下 libs\ 是用哪个 Python 版本装的，换版本时好自动重装
"%PY%" %PYARG% -c "import pathlib,sys;l=pathlib.Path(r'%LIBS%');l.mkdir(parents=True,exist_ok=True);(l/'.pystamp').write_text(str(sys.version_info[0])+'.'+str(sys.version_info[1]),encoding='utf-8')" >nul 2>nul
goto :eof

:probe_libs
rem 在独立环境里试着导入 libs\，成功即说明 ABI 匹配（返回 0），失败返回非 0。
rem 要求模块确实来自 libs\，避免系统 Python 里装了全局 numpy 时误判。
setlocal
set "PYTHONPATH=%LIBS%"
"%PY%" %PYARG% -c "import pathlib,numpy,faster_whisper;libs=pathlib.Path(r'%LIBS%').resolve();ok=all(libs in pathlib.Path(m.__file__).resolve().parents for m in (numpy,faster_whisper));raise SystemExit(0 if ok else 1)" >nul 2>nul
set "RC=%errorlevel%"
endlocal & exit /b %RC%

:install_failed
echo.
echo [错误] 依赖安装失败，常见原因：
echo    1. 网络问题 —— 试试挂代理，或用 启动.bat --mirror=你的源
echo    2. 磁盘空间不足 —— libs\ 需要约 2GB 可用空间
echo    3. Python 版本不对 —— 需要 3.12 - 3.14（推荐 3.13）；3.15 装不了 onnxruntime
echo    4. 32 位 Python —— 本项目只提供 64 位轮子，请装 64 位（x64）Python
echo.
echo 想确认当前环境：启动.bat --check
echo 处理好后重新双击「启动.bat」即可，已经装好的部分不会重装。
pause
exit /b 1
