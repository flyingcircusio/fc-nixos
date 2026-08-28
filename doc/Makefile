.PHONY: all html feeds serve clean test lint typecheck check

all: checkout-versioned-docs gen-platform-versions html feeds

gen-platform-versions:
	uv run --module tools.gen_platform_versions

checkout-versioned-docs:
	uv run --module tools.checkout_versioned_docs

html:
	uv run zensical build

# Release-notes RSS feed (zensical-feeds companion CLI -- zensical has
# no plugin API yet). Runs AFTER html: the feed lands in _build/ next
# to the HTML, so CI's artifact upload ships it automatically.
feeds:
	uv run zensical-feeds

serve: checkout-versioned-docs gen-platform-versions
	uv run zensical serve

VERSIONED_DIRS := 25.11 26.05

clean:
	rm -rf _build $(VERSIONED_DIRS:%=src/%)
	rm -f src/.checkout-manifest.json

test:
	uv run pytest
