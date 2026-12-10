@echo off
rem Installs AnimeTV.apk on a Fire TV over Wi-Fi, then turns ADB debugging off again
rem (anyone on the network could otherwise try to connect to the TV).
rem   install.cmd 192.168.1.50        install, then ADB debugging off
rem   install.cmd 192.168.1.50 keep   install, leave ADB debugging on
rem On the Fire TV first: Settings > My Fire TV > Developer options > ADB debugging = ON
rem (no Developer options? Settings > My Fire TV > About, press OK on the device name 7 times).
rem The IP address is under Settings > My Fire TV > About > Network.
if "%~1"=="" (
    echo Usage: install.cmd FIRE-TV-IP-ADDRESS
    exit /b 1
)
set ADB=%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe
"%ADB%" connect %~1:5555
echo If the TV shows "Allow USB debugging?", choose "Always allow from this computer" and OK, then press a key here.
pause >nul
"%ADB%" connect %~1:5555
"%ADB%" -s %~1:5555 install -r "%~dp0AnimeTV.apk"
if /i "%~2"=="keep" (
    echo ADB debugging left on. Turn it off under Settings ^> My Fire TV ^> Developer options when done.
    "%ADB%" disconnect %~1:5555
    exit /b 0
)
echo Turning ADB debugging off on the TV (turn it on again under Developer options for the next install).
"%ADB%" -s %~1:5555 shell settings put global adb_enabled 0
"%ADB%" disconnect %~1:5555
