@echo off
REM ============================================================
REM Text_Manager 唯一编译入口（Nuitka + PySide6）
REM 用法：在本目录执行本文件即可，无需改任何路径。
REM
REM v8.4.1：不再硬编码 Python 安装路径。
REM   jieba 的 dict.txt / analyse\idf.txt 是纯数据文件，
REM   Nuitka 不会自动带上（它只编 .py），漏了会导致
REM   编译版「关键词提取」静默返回空。这里用 python 自己
REM   查询 site-packages，换机器/换虚拟环境都不用改。
REM ============================================================
setlocal

REM Python 解释器：优先环境变量 TEXT_MANAGER_PY，其次 PATH 里的 python
if not defined TEXT_MANAGER_PY set TEXT_MANAGER_PY=python

for /f "delims=" %%i in ('%TEXT_MANAGER_PY% -c "import sysconfig;print(sysconfig.get_paths()['purelib'])"') do set PY_SITE=%%i
if not exist "%PY_SITE%\jieba\dict.txt" (
    echo [错误] 没找到 jieba 数据文件，请先执行：
    echo        %TEXT_MANAGER_PY% -m pip install nuitka PySide6 jieba pypinyin markdown
    echo        当前解析到的 site-packages = %PY_SITE%
    exit /b 1
)

%TEXT_MANAGER_PY% -m nuitka --standalone ^
    --enable-plugin=pyside6 ^
    --windows-console-mode=disable ^
    --windows-icon-from-ico=icon.ico ^
    --include-data-files=icon.ico=icon.ico ^
    --include-module=pypinyin ^
    --include-data-dir="%PY_SITE%\pypinyin"=pypinyin ^
    --include-module=tm_users ^
    --include-module=tm_login ^
    --include-package=jieba ^
    --include-data-files="%PY_SITE%\jieba\dict.txt"=jieba/dict.txt ^
    --include-data-files="%PY_SITE%\jieba\analyse\idf.txt"=jieba/analyse/idf.txt ^
    --follow-imports ^
    --jobs=4 ^
    --clang ^
    --remove-output ^
    --output-dir=build_output ^
    Text_Manager.py

if errorlevel 1 (
    echo [失败] 编译未通过，请看上面的报错。
    exit /b 1
)
echo [完成] 产物在 build_output\Text_Manager.dist\
endlocal
