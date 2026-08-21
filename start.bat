@echo off
rem ===== flightradar1090 - start =====
rem Jedina vec: backend server.py.
rem Ten si dump1090.exe spusti SAM (skryte na pozadi) a napoji se na
rem jeho SBS feed (port 30003). Jediny web je http://localhost:8081.
cd /d "%~dp0"

if not exist config.ini (
    echo Zakladam config.ini z config.example.ini...
    copy /y config.example.ini config.ini >nul
    echo.
    echo VYPLN si v config.ini polohu sve anteny - sekce [prijimac],
    echo klice lat a lon. Bez toho server nenabehne.
    echo.
    start notepad config.ini
    pause
    exit /b
)

if not exist backend\lookup.sqlite (
    echo Prvni spusteni - sestavuji vyhledavaci databazi...
    python backend\build_lookup.py
)

start "flightradar1090" python backend\server.py
timeout /t 4 /nobreak >nul
start http://localhost:8081
echo.
echo flightradar1090 bezi:  http://localhost:8081
echo (dump1090 bezi skryte na pozadi jako dekoder)
