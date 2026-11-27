@echo off
rem 把 requirements.txt 里的依赖装进 libs\（不污染全局 Python 环境）
setlocal
cd /d "%~dp0"

set "PY="
for %%P in (python.exe) do if not "%%~$PATH:P"=="" set "PY=%%~$PATH:P"
if not defined PY (
    echo [错误] 没找到 python.exe。
    echo        请安装 Python 3.10+ 并勾选 "Add python.exe to PATH"，然后重开本窗口。
    pause
    exit /b 1
)

echo 使用 Python：%PY%
"%PY%" -V
echo.

if not exist "%~dp0libs" mkdir "%~dp0libs"

echo [1/2] 安装程序依赖（约 600MB，首次会比较久）...
"%PY%" -m pip install -r "%~dp0requirements.txt" --target "%~dp0libs" --disable-pip-version-check
if errorlevel 1 goto failed

echo.
echo [2/2] 安装 torch（默认 CPU 版）...
"%PY%" -m pip install torch --index-url https://download.pytorch.org/whl/cpu --target "%~dp0libs" --disable-pip-version-check
if errorlevel 1 goto failed

echo.
echo 依赖安装完成，以后直接双击「启动.bat」即可。
echo.
echo [显卡加速] 想用 NVIDIA 显卡跑识别/翻译，请改装 CUDA 版 torch：
echo     python -m pip install torch --index-url https://download.pytorch.org/whl/cu132 --target libs --upgrade
echo     详见 README 的「显卡加速」一节。
pause
exit /b 0

:failed
echo.
echo [错误] 安装失败。常见原因：
echo    1. 网络连不上 PyPI —— 试试换源或挂代理后重跑
echo    2. 磁盘空间不足 —— libs\ 需要约 1GB
echo    3. Python 版本太旧 —— 需要 3.10 或更高
pause
exit /b 1
