.PHONY: test lint check

# All tests (stubs only; no docker, no network)
test:
	./scripts/test.sh

# shellcheck on every tracked shell script (CI runs this too)
lint:
	shellcheck $$(git ls-files '*.sh')

check: lint test
