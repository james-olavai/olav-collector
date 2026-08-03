#!/usr/bin/env bash
# Download all dependency wheels for offline Windows installation.
# Run this on a machine WITH internet access, then transfer the
# wheels/ directory to the air-gapped Windows host.
#
# Usage:
#   bash scripts/download_wheels.sh          # current Python
#   bash scripts/download_wheels.sh 3.12     # specific version

set -euo pipefail

PY_VERSION="${1:-}"
WHEELS_DIR="wheels"

if [ -n "$PY_VERSION" ]; then
    PYTHON_TARGET="--python-version $PY_VERSION --only-binary=:all:"
    echo "Downloading wheels for Python $PY_VERSION (Windows x86_64)..."
else
    PYTHON_TARGET="--only-binary=:all:"
    echo "Downloading wheels for current Python ($(python3 --version))..."
fi

mkdir -p "$WHEELS_DIR"

pip download \
    --dest "$WHEELS_DIR" \
    --platform win_amd64 \
    $PYTHON_TARGET \
    -r requirements.txt

echo ""
echo "Done. Transfer the '$WHEELS_DIR/' directory to the Windows host, then run:"
echo "  pip install --no-index --find-links wheels\\ -r requirements.txt"
