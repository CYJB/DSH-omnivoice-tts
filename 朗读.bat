@echo off
setlocal

REM ============================================================
REM  OmniVoice local reading tool
REM
REM   usage:
REM     speak.bat "TEXT"                 -> synthesize and PLAY
REM     speak.bat book.txt               -> read a whole .txt (auto split, play)
REM     speak.bat book.txt -o book.wav   -> concatenate a whole .txt into one wav
REM     speak.bat "TEXT" -o out.wav      -> write a wav only (no playback)
REM     speak.bat "TEXT" --voice NAME    -> pick a voice
REM     speak.bat --list                 -> list available voices
REM
REM   Long text is split at sentence boundaries (400 chars per chunk by
REM   default, override with --chunk N) and spoken while the rest synthesizes.
REM
REM   Needs a Python 3.8+ on PATH, or set OMNIVOICE_PYTHON to the venv
REM   python (see config.json "pythonExe"). speak.py itself only uses the
REM   standard library; the OmniVoice venv is what config.json points at.
REM ============================================================

set "ROOT=%~dp0"

if defined OMNIVOICE_PYTHON (
  set "PY=%OMNIVOICE_PYTHON%"
) else (
  set "PY=python"
)

if not exist "%ROOT%config.json" (
  echo [ERROR] config.json not found. Copy config.example.json to config.json
  echo         and fill in your local paths.
  pause
  exit /b 1
)

if "%~1"=="" (
  "%PY%" "%ROOT%speak.py" --list
  echo.
  echo usage: speak.bat "TEXT" or book.txt [-o out.wav] [--voice NAME] [--speed 1.2] [--chunk 400]
  pause
  exit /b 0
)

REM Play by default (this tool is called "read aloud"); writing to a file
REM with -o/--output stays silent unless the caller adds --play explicitly.
echo %* | findstr /i /c:"-o " /c:"--output" >nul
if errorlevel 1 (
  "%PY%" "%ROOT%speak.py" %* --play
) else (
  "%PY%" "%ROOT%speak.py" %*
)
exit /b %ERRORLEVEL%
