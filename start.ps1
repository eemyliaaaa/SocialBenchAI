$ErrorActionPreference = 'Stop'
$projectPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $projectPython)) {
    throw 'Project virtual environment missing. Create it with python -m venv .venv, then install requirements with .\.venv\Scripts\python.exe -m pip install -r requirements.txt.'
}
Push-Location $PSScriptRoot
try {
    & $projectPython app.py
    if ($LASTEXITCODE -ne 0) { throw "Application exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
