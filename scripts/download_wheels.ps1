# Download all dependency wheels for offline installation.
# Run on a Windows machine WITH internet access, then transfer wheels\ to the
# air-gapped host.
#
# Usage:
#   .\scripts\download_wheels.ps1
#   .\scripts\download_wheels.ps1 -PythonVersion 3.12

param(
    [string]$PythonVersion = ""
)

$WheelsDir = "wheels"
New-Item -ItemType Directory -Force -Path $WheelsDir | Out-Null

if ($PythonVersion) {
    Write-Host "Downloading wheels for Python $PythonVersion (Windows x86_64)..."
    pip download --dest $WheelsDir --platform win_amd64 `
        --python-version $PythonVersion --only-binary=:all: `
        -r requirements.txt
} else {
    $ver = python --version
    Write-Host "Downloading wheels for $ver..."
    pip download --dest $WheelsDir --only-binary=:all: -r requirements.txt
}

Write-Host ""
Write-Host "Done. Transfer the '$WheelsDir\' folder to the air-gapped host, then run:"
Write-Host "  pip install --no-index --find-links wheels\ -r requirements.txt"
