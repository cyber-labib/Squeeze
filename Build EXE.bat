@echo off
echo Building Squeeze.exe - this takes a few minutes, please wait...
py -m pip install --upgrade pyinstaller pillow imageio-ffmpeg
copy /Y "%~dp0Squeeze.pyw" "%~dp0Squeeze_build.py" >nul
py -m PyInstaller --noconsole --onefile --name Squeeze --collect-all imageio_ffmpeg "%~dp0Squeeze_build.py"
del "%~dp0Squeeze_build.py" >nul
echo.
echo Finished! Your app is in the "dist" folder: dist\Squeeze.exe
echo Send that one file to anyone - they don't need to install anything.
pause
