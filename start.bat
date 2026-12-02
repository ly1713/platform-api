@echo off
rem ============================================================================
rem  星采工作台 - Windows 双击启动
rem
rem  设计约束（每一条都对应一个真实踩坑）：
rem  1. chcp 65001 切 UTF-8，否则中文 Windows 默认 GBK 代码页会把下面的中文提示
rem     输出成乱码。本文件必须存成 **UTF-8 无 BOM**（有 BOM 时 cmd 会把第一行读坏），
rem     且行尾必须是 CRLF（LF 在 if 块里会被解析出诡异错误）。
rem  2. pushd "%~dp0" 而不是 cd：保留原目录，且对含空格/特殊字符的路径更稳。
rem  3. 优先用随包的 python\runtime\python.exe（绿色包内置解释器），没有才回落到
rem     系统 python —— 前者保证依赖一定齐，后者只用于开发机试跑打包目录。
rem  4. 用 goto 标签而不是 if(...) 块包错误提示：安装路径里若含 ")"，括号块会被
rem     提前闭合，报错信息变成语法错误。
rem  5. 结尾 pause：双击运行时窗口在程序退出后立刻关闭，没有 pause 用户连报错都
rem     来不及看，等于交互黑洞。
rem ============================================================================
setlocal enableextensions
chcp 65001 >nul 2>&1
title 星采工作台

pushd "%~dp0"
set "APPDIR=%~dp0"

set "PYTHON_EXE=%APPDIR%python\runtime\python.exe"
if exist "%PYTHON_EXE%" goto have_python
set "PYTHON_EXE=%APPDIR%runtime\python.exe"
if exist "%PYTHON_EXE%" goto have_python

where python >nul 2>&1
if errorlevel 1 goto no_python
set "PYTHON_EXE=python"

:have_python
echo 正在启动星采工作台...
"%PYTHON_EXE%" -m app.desktop %*
set "EXITCODE=%ERRORLEVEL%"

if "%EXITCODE%"=="0" goto done

echo.
echo 程序异常退出（代码 %EXITCODE%）。
echo 更详细的日志在数据目录的 logs 子目录下。
echo 如需查看数据目录位置，可运行：start.bat --print-data-dir
echo.
pause
goto done

:no_python
echo.
echo [启动失败] 找不到 Python 运行环境。
echo.
echo 程序目录应包含 python\runtime\python.exe（绿色包内置）。
echo 如果缺失，通常是解压不完整，或者安全软件删掉了文件。
echo 请重新完整解压发布包后重试。
echo.
echo 程序目录：%APPDIR%
echo.
pause
popd
exit /b 1

:done
popd
exit /b %EXITCODE%
