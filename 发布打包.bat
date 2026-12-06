@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ============================================================
rem  看图识地 发布打包：清运行数据 → 打 zip
rem
rem  为什么必须先清：dist\GeoLocator\data\config.json 是明文 API Key，
rem  runs\ 里是你的照片跑图记录——这两样绝不能进发布包。
rem  （exe 每次运行会重建 data\，所以每次打包前都要走这一步，本脚本已自动处理。）
rem ============================================================

set "NAME=v1.0"

if exist "dist\GeoLocator\data" (
    echo [1/3] 移走运行数据（含明文密钥与跑图记录）...
    if not exist "dist\_本机运行数据_勿上传\data" mkdir "dist\_本机运行数据_勿上传\data"
    robocopy "dist\GeoLocator\data" "dist\_本机运行数据_勿上传\data" /E /MOVE /NFL /NDL /NJH /NJS >nul
    if exist "dist\GeoLocator\data" rmdir /s /q "dist\GeoLocator\data"
) else (
    echo [1/3] dist\GeoLocator\data 不存在，跳过
)

echo [2/3] 打包 dist\GeoLocator → %NAME%.zip ...
if not exist "dist\GeoLocator\_licenses" mkdir "dist\GeoLocator\_licenses"
copy /y "LICENSE" "dist\GeoLocator\_licenses\LICENSE" >nul
copy /y "DISCLAIMER.md" "dist\GeoLocator\_licenses\DISCLAIMER.md" >nul
copy /y "THIRD_PARTY_NOTICES.md" "dist\GeoLocator\_licenses\THIRD_PARTY_NOTICES.md" >nul
if exist "THIRD_PARTY_LICENSES" robocopy "THIRD_PARTY_LICENSES" "dist\GeoLocator\_licenses\THIRD_PARTY_LICENSES" /E /NFL /NDL /NJH /NJS >nul
powershell -NoProfile -Command "Compress-Archive -Path 'dist\GeoLocator' -DestinationPath '%NAME%.zip' -Force"
if not exist "%NAME%.zip" (
    echo 打包失败，请看上方 PowerShell 报错。
    exit /b 1
)

echo [3/3] 复查 zip 里没有 data\ 与 config.json ...
powershell -NoProfile -Command ^
  "$bad = (Get-Item '%NAME%.zip').FullName; Add-Type -AssemblyName System.IO.Compression.FileSystem;" ^
  "$z = [IO.Compression.ZipFile]::OpenRead($bad);" ^
  "$leak = $z.Entries | Where-Object { $_.FullName -match 'data/config.json|data\\\\config.json|data/runs' };" ^
  "$z.Dispose(); if ($leak) { Write-Host '❌ zip 里发现敏感路径：'; $leak | ForEach-Object { Write-Host $_.FullName }; exit 1 } else { Write-Host '✓ zip 干净，可以上传' }"

echo.
echo 完成：%NAME%.zip
endlocal
