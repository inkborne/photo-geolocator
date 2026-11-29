@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   GeoLocator 一键打包
echo ============================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到 .venv，请先在本目录创建虚拟环境并安装依赖：
    echo    python -m venv .venv
    echo    .venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
    pause
    exit /b 1
)

echo [1/4] 结束可能正在运行的旧程序...
taskkill /IM GeoLocator.exe /F >nul 2>&1

echo [2/4] 抢救旧配置到 %%APPDATA%%（Key 不再跟着 dist 陪葬）...
if exist "dist\GeoLocator\data\config.json" (
    if not exist "%APPDATA%\GeoLocator" mkdir "%APPDATA%\GeoLocator"
    if not exist "%APPDATA%\GeoLocator\config.json" copy /y "dist\GeoLocator\data\config.json" "%APPDATA%\GeoLocator\config.json" >nul
)
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [3/4] 开始打包（约 1-3 分钟，请勿关闭窗口）...
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean GeoLocator.spec
if errorlevel 1 (
    echo.
    echo [失败] 打包出错，把上面红色报错发给我。
    pause
    exit /b 1
)

echo [4/4] 校验产物...
if not exist "dist\GeoLocator\GeoLocator.exe" (
    echo [失败] 没生成 dist\GeoLocator\GeoLocator.exe
    pause
    exit /b 1
)

echo.
echo ============================================
echo   打包完成
echo   程序：dist\GeoLocator\GeoLocator.exe
echo   说明：整个 dist\GeoLocator 文件夹一起拷走才能用
echo ============================================
echo.
set /p RUN=现在启动程序测试吗？(y/n):
if /i "%RUN%"=="y" start "" "dist\GeoLocator\GeoLocator.exe"
pause
