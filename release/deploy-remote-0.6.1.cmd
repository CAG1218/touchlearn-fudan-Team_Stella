@echo off
setlocal
pushd "%~dp0"
set SERVER=root@47.103.61.115
set ARCHIVE=touchlearn-0.6.1.tar.gz
set APP_DIR=/opt/touchlearn-fudan-Team_Stella

echo ============================================
echo TouchLearn v0.6.1 deployment
echo Package: %CD%\%ARCHIVE%
echo Server:  %SERVER%
echo Target:  %APP_DIR%
echo ============================================
echo.

if not exist "%ARCHIVE%" (
  echo Package not found: %CD%\%ARCHIVE%
  goto fail
)

echo [1/3] Upload package. Enter the root password when prompted.
scp "%ARCHIVE%" %SERVER%:/root/
if errorlevel 1 goto fail

echo.
echo [2/3] Extract the update script and rebuild on the server.
echo       Enter the root password again. The rebuild takes 3-8 minutes.
echo       deploy/.env and the touchlearn-outputs volume are backed up first.
ssh %SERVER% "tar -xzf /root/touchlearn-0.6.1.tar.gz -O deploy/install-update.sh | sed 's/\r$//' > /root/install-update-061.sh && bash -n /root/install-update-061.sh && APP_DIR=%APP_DIR% bash /root/install-update-061.sh /root/touchlearn-0.6.1.tar.gz"
if errorlevel 1 goto fail

echo.
echo [3/3] Local health check.
curl -fsS http://47.103.61.115:8765/api/health
if errorlevel 1 goto fail
echo.

echo Deployment finished. Expected version: 0.6.1
pause >nul
popd
exit /b 0

:fail
echo.
echo Deployment failed. Send a screenshot of this window to the assistant.
pause
popd
exit /b 1