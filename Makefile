PYTHON ?= python3

.PHONY: all contracts build test release
all: build

# Rust and Python wire types and schemas derive from contracts/proto/uenv/v1.
contracts:
	$(PYTHON) scripts/build_contracts.py

build:
	cargo build --workspace --locked

test:
	cargo test --workspace --locked
	$(PYTHON) -m unittest discover -s python/uenv_sdk/tests
	$(PYTHON) -m unittest discover -s python/uenv_worker/tests
	$(PYTHON) -m unittest discover -s tests

release:
	@test -n "$(VERSION)" || (echo "Set VERSION to an explicit release version"; exit 2)
	$(PYTHON) scripts/build_release.py --version "$(VERSION)"
