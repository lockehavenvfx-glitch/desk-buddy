# First-time setup of this repo on a Windows PC. Safe to run again.
#
#   powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1
#
# It only writes inside the repo folder: a Python environment in .venv, and (on the first
# firmware build) PlatformIO's toolchains in .platformio. It does not flash the board, install
# the background bridge, or touch your Claude Code settings: it prints those commands at the end
# for you to run when the board is plugged in. See docs\README_WINDOWS.md.

# Not "Stop": Windows PowerShell 5.1 turns anything a native program prints on stderr (pip
# warnings, unittest's normal output) into an error when output is redirected. Exit codes are
# checked explicitly instead.
$ErrorActionPreference = "Continue"
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $repo

function Find-Python {
    foreach ($candidate in @(@("py", "-3.10"), @("py", "-3"), @("python"))) {
        $exe = $candidate[0]
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        $rest = @($candidate | Select-Object -Skip 1)
        $version = & $exe @rest -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $version) {
            $parts = $version.Trim().Split(".")
            if ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 10) { return ,@($exe) + $rest }
        }
    }
    return $null
}

Write-Host "== desk-buddy setup in $repo"

$python = Find-Python
if (-not $python) {
    Write-Host "Python 3.10 or newer was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this script again."
    exit 1
}
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "Note: git was not found on PATH. It is only needed to pull updates."
}

$venvPython = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "== creating .venv"
    $exe = $python[0]; $rest = @($python | Select-Object -Skip 1)
    & $exe @rest -m venv (Join-Path $repo ".venv")
    if ($LASTEXITCODE -ne 0) { Write-Host "Creating the virtual environment failed."; exit 1 }
}

Write-Host "== installing Python packages into .venv (a few minutes the first time)"
& $venvPython -m pip install --quiet --disable-pip-version-check --upgrade pip
& $venvPython -m pip install --quiet --disable-pip-version-check -e "${repo}[art,flash,dev,calendar]"
if ($LASTEXITCODE -ne 0) { Write-Host "Package install failed; see the messages above."; exit 1 }

Write-Host "== checking the install (contract tests, no board needed)"
$testOutput = cmd /c "`"$venvPython`" -m unittest discover -s tests\contracts -t . 2>&1"
$testExit = $LASTEXITCODE
$testOutput | Select-Object -Last 3
if ($testExit -ne 0) { $testOutput | Select-Object -Last 40; Write-Host "The contract tests failed on this machine; fix that before going on."; exit 1 }

Write-Host "== serial ports on this PC"
& $venvPython -m deskbuddy.device.serial_scan
$global:LASTEXITCODE = 0   # "no board plugged in" is not a setup failure

Write-Host @"

Setup finished. Nothing outside $repo was changed.

Next, with the board plugged in by a USB DATA cable (see docs\README_WINDOWS.md for details):

  1. Bake the art                 .\.venv\Scripts\python.exe -m deskbuddy.art.bake
  2. Look at it first (optional)  .\.venv\Scripts\python.exe -m deskbuddy.art.preview --herd
  3. See what a flash would do    .\.venv\Scripts\python.exe -m deskbuddy.flash --dry-run
  4. Flash firmware + art         .\.venv\Scripts\python.exe -m deskbuddy.flash
       (the first build downloads PlatformIO toolchains, 1 to 2 GB, into .platformio)
  5. Sounds (optional, muted or not is up to sounds.json)
                                  .\.venv\Scripts\python.exe tools\make_sounds.py
                                  .\.venv\Scripts\python.exe tools\make_gag_sounds.py
  6. Background bridge at logon   .\.venv\Scripts\python.exe -m deskbuddy.service_install
  7. Claude Code hooks            .\.venv\Scripts\python.exe -m deskbuddy.hooks

Steps 6 and 7 write outside the repo: %USERPROFILE%\.desk-buddy, one scheduled task, and
%USERPROFILE%\.claude\settings.json (backed up first). Both have --uninstall.
"@
exit 0
