.PHONY: test coverage crap crap-baseline install uninstall

## test: run the unit tests
test:
	python3 -m unittest discover -s tests -v

## coverage: run the tests under coverage.py and write .crap/coverage.json for `crap`
coverage:
	mkdir -p .crap
	uvx coverage run --data-file=.crap/.coverage --branch --source=src -m unittest discover -s tests -q; \
	uvx coverage json --data-file=.crap/.coverage -q -o .crap/coverage.json

## crap: re-run coverage and gate CRAP scores against .crap/baseline.json
crap:
	crap check --recompute

## crap-baseline: re-run coverage and accept the current CRAP scores as the baseline
crap-baseline:
	crap baseline --recompute

## install: install (or reinstall) `crap` on PATH (~/.local/bin) with uv, editable from this checkout
install:
	uv tool install --force --editable .

## uninstall: remove the global `crap`
uninstall:
	uv tool uninstall crap-score
