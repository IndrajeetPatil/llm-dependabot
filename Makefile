# Common operations for llm-dependabot. Run `make help` for the list.

# The CLI, run from this checkout's locked environment.
CLI := uv run --locked --no-dev llm-dependabot
ACTIONS_LOCK_VERSION := v0.5.1
# Checksums for github/gh-actions-lock release binaries at ACTIONS_LOCK_VERSION.
# The assets download anonymously, so installing needs no GitHub token. Keep
# the version and linux-amd64 checksum in step with security.yml.
ACTIONS_LOCK_SHA256_linux-amd64 := 94009f287cfcc046ff371824824c203a8a44c981ca2dac344052744897c29c3a
ACTIONS_LOCK_SHA256_linux-arm64 := b51f0ba96784950bf945272c7e0d3f9fb4c53d378b37070f8eb6cdbe71b190a8
ACTIONS_LOCK_SHA256_darwin-amd64 := daed4b624525ca04e088e1310dd80e06a410116ece41554b9f1d582b93a2c909
ACTIONS_LOCK_SHA256_darwin-arm64 := 223fa3e843a560a23964a5d0e037f500ad42b4e0c57b995f1ec99766355ae11e
ACTIONS_LOCK_PLATFORM := $(shell uname -s | tr A-Z a-z)-$(shell uname -m | sed -e s/x86_64/amd64/ -e s/aarch64/arm64/)
ACTIONS_LOCK_DIR := $(or $(XDG_CACHE_HOME),$(HOME)/.cache)/gh-actions-lock-$(ACTIONS_LOCK_VERSION)/gh-actions-lock
LOG_DIR := $(HOME)/Library/Logs/llm-dependabot
DAYS ?= 30
# The last digits of the mutant numbers that `mutation-test` runs; CI splits
# them into shards.
MUTANT_DIGITS ?= 0123456789

SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

.DEFAULT_GOAL := help
.PHONY: help setup self-update update-deps install uninstall list status dashboard cleanup clean-logs run dry-run lint format format-check typecheck typecoverage test mutation-test deadcode audit build check hooks hooks-install actions-lock-install actions-lock actions-lock-verify actions-lock-verify-local check-actions-lock-version docs docs-serve

##@ General

help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "; printf "\n\033[1mUsage:\033[0m make \033[36m<target>\033[0m\n"} \
		/^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) } \
		/^[a-zA-Z_-]+:.*## / { printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2 } \
		END { printf "\n" }' $(MAKEFILE_LIST)

##@ Setup

setup: ## Interactive first-time setup (Brewfile, sign-ins, private repos, hooks, launchd, Full Disk Access)
	@command -v brew >/dev/null || { echo "Install Homebrew first: https://brew.sh"; exit 1; }
	@brew bundle check --no-upgrade >/dev/null || { \
		brew bundle check --no-upgrade --verbose || true; \
		printf "Install the missing Brewfile packages? [Y/n] "; read answer; \
		case "$$answer" in [nN]*) exit 1;; esac; \
		brew bundle install --no-upgrade; \
	}
	$(CLI) setup
	@$(MAKE) --no-print-directory actions-lock-install

self-update: ## Pull merged changes into this checkout, then reinstall the app and agents
	@test "$$(git branch --show-current)" = main || { echo "Check out main first: git switch main"; exit 1; }
	@git diff --quiet HEAD || { echo "Commit or stash local changes first"; exit 1; }
	git pull --ff-only --quiet
	@brew bundle check --no-upgrade >/dev/null || brew bundle install --no-upgrade
	$(CLI) install

update-deps: ## Upgrade the locked dependencies, the standalone scripts' locks, and the prek hook revisions
	uv sync --upgrade
	uv lock --upgrade --script hooks/check_private_names.py
	uv lock --upgrade --script hextools/sticker.py
	prek update

##@ Schedule

install: ## Build the app, then write and load the launchd agents
	$(CLI) install

uninstall: ## Unload and remove the launchd agents
	$(CLI) uninstall

##@ Runs

list: ## Show which repositories fall into which group
	$(CLI) list

status: ## Show the schedule and pending pull requests
	$(CLI) status

dashboard: ## Build an HTML dashboard of past runs and their pull requests, and open it
	$(CLI) dashboard

cleanup: ## Clean up after merged or closed pull requests
	$(CLI) cleanup

clean-logs: ## Delete run logs older than DAYS days (default 30): make clean-logs [DAYS=7]
	@if [ -d "$(LOG_DIR)" ]; then \
		find "$(LOG_DIR)" -mindepth 1 -mtime +$(DAYS) -delete -print; \
	else \
		echo "No logs in $(LOG_DIR)"; \
	fi

run: ## Run a group's due prompts now: make run GROUP=python [REPO=name] [PROMPT=name]
	@test -n "$(GROUP)" || { echo "usage: make run GROUP=<group> [REPO=<name>] [PROMPT=<name>]"; exit 2; }
	$(CLI) run $(GROUP) $(if $(REPO),--repo $(REPO)) $(if $(PROMPT),--prompt $(PROMPT))

dry-run: ## List what a group would run: make dry-run GROUP=python [PROMPT=name]
	@test -n "$(GROUP)" || { echo "usage: make dry-run GROUP=<group> [PROMPT=<name>]"; exit 2; }
	$(CLI) run $(GROUP) --dry-run $(if $(PROMPT),--prompt $(PROMPT))

##@ Development

lint: ## Lint with ruff
	uv run --locked ruff check

# Twice: formatting can split a line into a multi-line call, which then needs
# its own trailing comma.
format: ## Add missing trailing commas, then format with ruff
	uv run --locked ruff check --select missing-trailing-comma --fix --quiet
	uv run --locked ruff format --quiet
	uv run --locked ruff check --select missing-trailing-comma --fix --quiet
	uv run --locked ruff format

format-check: ## Check formatting with ruff
	uv run --locked ruff format --check

typecheck: ## Type-check with ty against the project's environment
	uv run --locked ty check
	uv check --preview-features check-command --script hextools/sticker.py

# hextools/sticker.py is a standalone uv script whose dependencies are not in
# the project environment; typecheck checks it with `uv check --script`.
typecoverage: ## Require complete strict type coverage with pyrefly
	uv run --locked pyrefly coverage check --fail-under 100 --strict --extend-project-excludes 'hextools/**'

test: ## Run the pytest suite, requiring full line and branch coverage
	uv run --locked coverage run -m pytest
	uv run --locked coverage report

# mutmut lists every mutant it did not kill; each must be killed, so the
# target shows their diffs and fails while any remain. It lists mutants
# outside MUTANT_DIGITS as "not checked", so only the shard's own count.
mutation-test: ## Mutate the source with mutmut, failing unless the tests kill every mutant (MUTANT_DIGITS=05 tests one shard)
	rm -rf mutants
	uv run --locked mutmut run "*__mutmut_*[$(MUTANT_DIGITS)]"
	@results=$$(uv run --locked mutmut results); \
	survivors=$$(grep -E '__mutmut_[0-9]*[$(MUTANT_DIGITS)]: ' <<< "$$results" | cut -d: -f1 || true); \
	if [[ -n "$$survivors" ]]; then \
		for mutant in $$survivors; do uv run --locked mutmut show "$$mutant"; done; \
		echo "$$(wc -w <<< "$$survivors" | tr -d ' ') mutant(s) not killed; see docs/development.md#mutation-testing" >&2; \
		exit 1; \
	fi; \
	echo "The tests killed every mutant"

deadcode: ## Find unused code with unref
	uv run --locked unref check

audit: ## Check dependencies for known vulnerabilities (uv audit) and declarations (deptry)
	uv audit --preview-features audit-command --script hooks/check_private_names.py
	# GHSA-rr9w-vmjp-9cg9 affects only PIL.ImageMath, which the sticker script never
	# uses; the ignore lapses once Pillow publishes a fix.
	uv audit --preview-features audit-command --script hextools/sticker.py \
		--ignore-until-fixed GHSA-rr9w-vmjp-9cg9
	uv audit --preview-features audit-command --locked
	uv run --locked deptry src

build: ## Build the package's sdist and wheel into dist/
	uv build --clear

check: lint format-check typecheck typecoverage test deadcode audit build ## Run all development checks and build the package

hooks: ## Run every prek hook on all files
	prek run --all-files

hooks-install: ## Install the prek git hooks (pre-commit and commit-msg)
	prek install

actions-lock-install: ## Install the pinned gh-actions-lock extension the actions.lock hook needs
	@if [[ "$$(gh actions-lock --version 2>/dev/null)" == "actions-lock version $(ACTIONS_LOCK_VERSION)" ]]; then \
		echo "gh-actions-lock $(ACTIONS_LOCK_VERSION) is installed"; \
	else \
		sha="$(ACTIONS_LOCK_SHA256_$(ACTIONS_LOCK_PLATFORM))"; \
		[[ -n "$$sha" ]] || { echo "No pinned checksum for $(ACTIONS_LOCK_PLATFORM)." >&2; exit 1; }; \
		mkdir -p "$(ACTIONS_LOCK_DIR)"; \
		curl -fsSL -o "$(ACTIONS_LOCK_DIR)/gh-actions-lock" \
			"https://github.com/github/gh-actions-lock/releases/download/$(ACTIONS_LOCK_VERSION)/$(ACTIONS_LOCK_PLATFORM)"; \
		echo "$$sha  $(ACTIONS_LOCK_DIR)/gh-actions-lock" | shasum -a 256 --check --quiet; \
		chmod +x "$(ACTIONS_LOCK_DIR)/gh-actions-lock"; \
		gh extension remove actions-lock >/dev/null 2>&1 || true; \
		cd "$(ACTIONS_LOCK_DIR)" && gh extension install .; \
	fi

check-actions-lock-version:
	@version=$$(gh actions-lock --version 2>/dev/null) || { \
		echo "Install gh-actions-lock $(ACTIONS_LOCK_VERSION) with: make actions-lock-install" >&2; \
		exit 1; \
	}; \
	if [[ "$$version" != "actions-lock version $(ACTIONS_LOCK_VERSION)" ]]; then \
		echo "Expected actions-lock $(ACTIONS_LOCK_VERSION), found $$version." >&2; \
		exit 1; \
	fi

actions-lock: check-actions-lock-version ## Regenerate .github/workflows/actions.lock, keeping full-SHA refs
	gh actions-lock --no-interactive --no-narrow
	gh actions-lock --verify

actions-lock-verify: actions-lock-install ## Check actions.lock's pins online (needs a GitHub login)
	gh actions-lock --verify

actions-lock-verify-local: actions-lock-install ## Check offline that actions.lock covers every workflow's actions
	gh actions-lock --verify-local

##@ Documentation

docs: ## Build the documentation site into site/, failing on any warning
	uv run --locked --group docs zensical build --strict --clean

docs-serve: ## Preview the documentation site at http://localhost:8000
	uv run --locked --group docs zensical serve --open
