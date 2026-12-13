@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
set "PY=.venv\Scripts\python.exe"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"

if not exist "%PY%" (
    if exist "%LocalAppData%\Programs\Python\Python311\python.exe" (
        "%LocalAppData%\Programs\Python\Python311\python.exe" -m venv .venv
    ) else if exist "%ProgramFiles%\Python311\python.exe" (
        "%ProgramFiles%\Python311\python.exe" -m venv .venv
    ) else (
        python -m venv .venv
    )
)
if not exist "%PY%" goto fail
"%PY%" -m pip install -q -r requirements.txt pyinstaller || goto fail
"%PY%" -c "import tkinter; tkinter.Tcl().eval('info library')" || goto fail
"%PY%" -m unittest discover -s tests || goto fail
"%PY%" -m PyInstaller --clean --noconfirm --onefile --windowed ^
    --name DiskViever --specpath build --icon "%CD%\assets\disk.ico" ^
    --add-data "%CD%\assets\disk.ico;assets" ^
    --hidden-import matplotlib.backends.backend_tkagg ^
    --collect-submodules send2trash "%CD%\main.py" || goto fail

"%PY%" -c "from PyInstaller.archive.readers import CArchiveReader; exe=CArchiveReader('dist/DiskViever.exe'); assert 'tkinter' in exe.open_embedded_archive('PYZ.pyz').toc, 'Missing tkinter'" || goto fail
echo Готово: %CD%\dist\DiskViever.exe
if /i not "%~1"=="--quiet" pause
exit /b 0

:fail
echo Ошибка сборки. Проверьте сообщения выше.
if /i not "%~1"=="--quiet" pause
exit /b 1
