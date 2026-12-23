@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PY=python"
python -B -c "import sys; sys.exit(sys.version_info[:2] < (3, 11))" >nul 2>&1
if errorlevel 1 set "PY=py -3"
%PY% -B -c "import sys; sys.exit(sys.version_info[:2] < (3, 11))" >nul 2>&1
if errorlevel 1 goto missing
echo [1/2] 正在运行离线测试...
%PY% -B -m unittest discover -s tests -v
if errorlevel 1 goto failed
if /i "%~1"=="--test" goto done
echo [2/2] 正在更新公开订阅，媒体检测可能需要几分钟...
%PY% -B update_iptv.py --timeout 6 --budget 600 --workers 12
if errorlevel 1 goto failed
echo 主订阅已更新。请查看本目录的 my_tv.m3u 和 last_run.json 。
:done
set "RC=0"
goto finish
:missing
echo 需要 Python 3.11 或更高版本。
set "RC=1"
goto finish
:failed
echo 更新未完成。请查看上方提示和 last_run.json 。
set "RC=2"
:finish
popd
if /i not "%~1"=="--test" pause
exit /b %RC%
