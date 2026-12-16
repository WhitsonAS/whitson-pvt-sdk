# ── code generation ───────────────────────────────────────────────
BASE_URL := "http://localhost:4000/external"

generate version:
    uv run python scripts/generate_sdk.py {{quote(version)}} --base-url {{quote(BASE_URL)}}

generate-models version:
    uv run python scripts/generate_sdk.py {{quote(version)}} --base-url {{quote(BASE_URL)}} --models-only

generate-endpoints version:
    uv run python scripts/generate_sdk.py {{quote(version)}} --base-url {{quote(BASE_URL)}} --endpoints-only

generate-check version:
    uv run python scripts/generate_sdk.py {{quote(version)}} --base-url {{quote(BASE_URL)}} --check

generate-all:
    uv run python scripts/generate_sdk.py all --base-url {{quote(BASE_URL)}}

# ── lint & typecheck ──────────────────────────────────────────────
install-hooks:
    uv run prek install --hook-type commit-msg

[positional-arguments]
lint +files='whitson_pvt_sdk/':
    uv run ruff check "$@"

[positional-arguments]
lint-fix +files='whitson_pvt_sdk/':
    uv run ruff check "$@" --fix

format:
    uv run ruff format whitson_pvt_sdk/

fmt format:


[positional-arguments]
ty *files:
    uv run ty check --extra-search-path scripts --force-exclude "$@"

check: lint format ty
    @echo "All checks passed"

# ── test ───────────────────────────────────────────────────────────
test:
    uv run pytest tests/ -v

integration:
    uv run pytest tests/integration/ -v -m integration -o addopts=''

test-cov:
    uv run pytest tests/ -v --cov=whitson_pvt_sdk --cov-report=term-missing

# ── build ─────────────────────────────────────────────────────────
build:
    rm -rf dist
    uv build

publish-check: build
    uvx twine check dist/*

[positional-arguments]
validate-version version:
    #!/usr/bin/env bash
    set -euo pipefail
    number='(0|[1-9][0-9]*)'
    if [[ ! "$1" =~ ^${number}\.${number}\.${number}((a|b|rc)${number})?$ ]]; then
      echo "Use a release version such as 1.4.1 or 2.0.0rc1, without a leading v or leading zeros" >&2
      exit 1
    fi

bump-version version: (validate-version version)
    uv version {{quote(version)}}
    uv run python scripts/check_version.py {{quote(version)}}

prepare-release version='': test lint ty publish-check

release-notes version='':
    uv run python scripts/release_notes.py {{quote(version)}}

# Create the GitHub release; a pre-release, or a release below the Latest release's major version, is not marked Latest.
[positional-arguments]
github-release version target='HEAD': (validate-version version)
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ "$1" =~ (a|b|rc)[0-9]+$ ]]; then
      release_flags=(--prerelease --latest=false)
    else
      latest_tag="$(gh release view --json tagName --jq .tagName)"
      latest_version="${latest_tag#v}"
      release_flags=(--latest=true)
      if [ "${1%%.*}" -lt "${latest_version%%.*}" ]; then release_flags=(--latest=false); fi
    fi
    uv run python scripts/release_notes.py "$1" > /tmp/whitson-pvt-sdk-release-notes.md
    gh release create "v$1" --target "$2" --title "v$1" "${release_flags[@]}" --notes-file /tmp/whitson-pvt-sdk-release-notes.md

# Dispatch the GitHub release workflow; CI bumps, validates, tags, releases, and publishes.
release version ref=`git branch --show-current`:
    gh workflow run publish.yml --ref {{quote(ref)}} -f version={{quote(version)}}

# ── run all ───────────────────────────────────────────────────────
all: generate-all lint-fix format ty build
