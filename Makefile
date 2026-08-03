PYTHON ?= python3

.PHONY: help wheels test clean

help:
	@echo "Usage:"
	@echo "  make wheels            Download Windows wheels for offline install"
	@echo "  make wheels PY=3.11    Download for specific Python version"
	@echo "  make test              Dry-run collection"
	@echo "  make clean             Remove downloaded wheels"

wheels:
	@echo "Downloading Windows (win_amd64) wheels for offline installation..."
	mkdir -p wheels
	$(PYTHON) -m pip download \
	    --dest wheels \
	    --platform win_amd64 \
	    --python-version $(or $(PY),3.12) \
	    --only-binary=:all: \
	    -r requirements.txt
	@echo ""
	@echo "Transfer the wheels/ directory to the Windows host, then run:"
	@echo "  pip install --no-index --find-links wheels\\ -r requirements.txt"

test:
	$(PYTHON) collect.py --dry-run

clean:
	rm -rf wheels/
