@echo off
setlocal EnableExtensions DisableDelayedExpansion

set "DSA_EXIT_CODE=0"
set "DSA_PUSHED=0"

pushd "%~dp0" >nul 2>nul
if errorlevel 1 (
    echo ERROR: Cannot open the DragonSword Accessibility folder.
    set "DSA_EXIT_CODE=1"
    goto refuse
)
set "DSA_PUSHED=1"

set "DSA_LAYOUT=azerty"
if not "%~2"=="" (
    echo ERROR: Use no argument, azerty, or qwerty.
    set "DSA_EXIT_CODE=2"
    goto refuse
)
if "%~1"=="" goto layout_ready
if /I "%~1"=="azerty" (
    set "DSA_LAYOUT=azerty"
    goto layout_ready
)
if /I "%~1"=="qwerty" (
    set "DSA_LAYOUT=qwerty"
    goto layout_ready
)
echo ERROR: Use no argument, azerty, or qwerty.
set "DSA_EXIT_CODE=2"
goto refuse

:layout_ready
where.exe py >nul 2>nul
if errorlevel 1 (
    echo ERROR: Python launcher "py" is not available.
    set "DSA_EXIT_CODE=1"
    goto refuse
)

if not exist "src\dragonsword_accessibility\__main__.py" (
    echo ERROR: Missing required application file.
    set "DSA_EXIT_CODE=1"
    goto refuse
)
if not exist "profiles\supported\1.0.9\build.json" (
    echo ERROR: Missing supported profile: profiles\supported\1.0.9\build.json
    set "DSA_EXIT_CODE=1"
    goto refuse
)
if not exist "profiles\supported\1.0.9\active-slot.base0.json" (
    echo ERROR: Missing supported profile: profiles\supported\1.0.9\active-slot.base0.json
    set "DSA_EXIT_CODE=1"
    goto refuse
)
if not exist "profiles\supported\1.0.9\target-lock.json" (
    echo ERROR: Missing supported profile: profiles\supported\1.0.9\target-lock.json
    set "DSA_EXIT_CODE=1"
    goto refuse
)

set "PYTHONPATH=%~dp0src"
set "PYTHONDONTWRITEBYTECODE=1"
set "DSA_LAYOUT_LABEL=AZERTY"
if /I "%DSA_LAYOUT%"=="qwerty" set "DSA_LAYOUT_LABEL=QWERTY"

echo DragonSword Accessibility
echo Starting foreground BASIC_ATTACK assist...
echo Layout: %DSA_LAYOUT_LABEL%
echo Controls: F8 enable/disable, F9 emergency stop, F10 quit
echo.
echo DragonSword must already be running.
echo Steam and DragonSword should not be elevated.
echo The assist works only while DragonSword is foreground.
echo.

py -m dragonsword_accessibility --basic-attack-assist --basic-attack-interval-ms 500 --basic-attack-max-actions 240 --keyboard-layout "%DSA_LAYOUT%" --build-profile "profiles\supported\1.0.9\build.json" --verify-read-path --observation-profile "profiles\supported\1.0.9\active-slot.base0.json" --target-observation-profile "profiles\supported\1.0.9\target-lock.json"
set "DSA_EXIT_CODE=%ERRORLEVEL%"
if not "%DSA_EXIT_CODE%"=="0" (
    echo.
    echo ERROR: DragonSword Accessibility exited with code %DSA_EXIT_CODE%.
    echo Startup was refused. This profile pack accepts only the exact validated DragonSword 1.0.9 executable.
    echo Verify the game version and do not edit profile digests or offsets to bypass validation.
    goto refuse
)

popd
endlocal & exit /b 0

:refuse
if "%DSA_PUSHED%"=="1" popd
pause >nul
endlocal & exit /b %DSA_EXIT_CODE%
