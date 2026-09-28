PYTHON ?= python3

.PHONY: all contracts build test test-integration release
all: build

# Rust and Python wire types and schemas derive from contracts/proto/uenv/v1.
contracts:
	$(PYTHON) contracts/tools/build_contracts.py

build:
	cargo build --workspace --locked

test:
	cargo test --workspace --locked
	$(PYTHON) -m unittest discover -s python/uenv_sdk/tests
	$(PYTHON) -m unittest discover -s python/uenv_worker/tests
	$(PYTHON) -m unittest discover -s tests
	$(PYTHON) -m unittest discover -s tests/integration

# Real Linux service tests get their own mount namespace. No host mounts are removed.
test-integration:
	@test -n "$(UENV_SERVICE_TEST_ROOT)" || (echo "Set UENV_SERVICE_TEST_ROOT to a prepared, dedicated test runtime"; exit 2)
	unshare --mount --propagation private -- $(PYTHON) -m unittest discover -s tests/integration -v

release:
	@test -n "$(VERSION)" || (echo "Set VERSION to an explicit release version"; exit 2)
	$(PYTHON) scripts/build_release.py --version "$(VERSION)"
