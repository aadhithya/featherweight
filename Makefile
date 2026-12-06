.PHONY: skill all-docs docs docs-build build up down clean clean-all test lint format typecheck check hooks e2e package-check coverage test-core test-tools test-jobs test-chat test-patterns test-docs pipeline example-skills example-launching example-resume example-results example-jobs example-takeover example-observability example-chat example-chat-api example-chat-attach example-background example-mcp book-build book-chapter book-run book-chat book-shell shell

build:
	docker compose build

up:
	docker compose up -d

down:
	docker compose down

# Remove the container and image. The sqlite files in the project directory (featherweight.db, e2e.db) are kept.
clean:
	docker compose down --rmi local --remove-orphans

# Same as clean, and also delete the sqlite files.
clean-all:
	docker compose down --rmi local --volumes --remove-orphans
	rm -f featherweight.db e2e.db

# The tests get blank API keys and tokens, whatever .env or your shell has, so a test can never make a paid or authenticated call.
NO_KEYS = -e GOOGLE_API_KEY= -e GEMINI_API_KEY= -e ANTHROPIC_API_KEY= -e OPENAI_API_KEY= -e GITHUB_TOKEN=

# Only this target starts the `postgres` service: the tests of PostgresMetadataStore run against it (FTW_TEST_POSTGRES_URL is set in compose.yaml).
# The others run with `--no-deps`, because nothing else uses Postgres.
test:
	docker compose run --rm $(NO_KEYS) featherweight pytest

# One suite (scripts/test_report.py says which files each one has): quick feedback while you work on one area. E.g.
# `make test-jobs ARGS="-k lease"`. A suite alone is not held to a coverage minimum: `make coverage` is.
TEST_RUN = docker compose run --rm $(NO_KEYS) featherweight sh -c

# The tests that read the documentation (scripts/ci_scope.py): what a pull request that changes documentation only runs.
test-docs:
	$(TEST_RUN) 'pytest $$(python scripts/ci_scope.py files) $(ARGS)'

test-core test-tools test-jobs test-chat test-patterns:
	$(TEST_RUN) 'pytest $$(python scripts/test_report.py files $(@:test-%=%)) $(ARGS)'

# All the tests with coverage. It fails under 95% overall or 90% in a suite, and writes the badges and the map of
# TESTING.md (docs/assets): commit them with your change. Every pull request runs this, and fails when they are out of date.
coverage:
	docker compose run --rm $(NO_KEYS) -u $$(id -u):$$(id -g) -e HOME=/tmp -e COVERAGE_FILE=/tmp/.coverage -e PYTHONDONTWRITEBYTECODE=1 featherweight sh -c '\
		coverage run --branch --source=src/featherweight -m pytest -q -p no:cacheprovider && \
		coverage json -q -o /tmp/coverage.json && \
		pytest --collect-only -q -p no:cacheprovider > /tmp/ids.txt && \
		python scripts/test_report.py report /tmp/coverage.json /tmp/ids.txt'

# Lint, formatting and types (ruff and ty, from uv.lock). `make check` runs all three without changing files.
lint:
	docker compose run --rm --no-deps featherweight ruff check .

format:
	docker compose run --rm --no-deps featherweight ruff format .

typecheck:
	docker compose run --rm --no-deps featherweight ty check

check:
	docker compose run --rm --no-deps featherweight sh -c "ruff check . && ruff format --check . && ty check"

# Copy the guides of docs/ into the skill (skills/featherweight/references). The tests fail when they are out of date.
skill:
	python3 scripts/build_skill.py

# The documentation site (mkdocs.yml), in the container, as your user: `make docs` serves it at http://localhost:8001 (`make docs DOCS_PORT=9000` for another port), `make docs-build`
# builds it into ./site (git-ignored) and fails on a broken link or a docstring problem. The release workflow publishes it.
DOCS_PORT ?= 8001
DOCS_RUN = docker compose run --rm --no-deps -u $$(id -u):$$(id -g) -e HOME=/tmp featherweight

docs:
	@echo "The documentation: http://localhost:$(DOCS_PORT)"
	docker compose run --rm --no-deps -p $(DOCS_PORT):$(DOCS_PORT) -u $$(id -u):$$(id -g) -e HOME=/tmp featherweight mkdocs serve -a 0.0.0.0:$(DOCS_PORT)

docs-build:
	$(DOCS_RUN) mkdocs build --strict

# Put all the documentation in one file, ALL_DOCS.md at the root (git-ignored): the README, docs/ (guides, specs, book) and the examples' READMEs.
all-docs:
	python3 scripts/build_all_docs.py

# Install the git hooks (conventional commit messages, ruff, ty, unit tests) in this clone. Run on the host, not in the container.
hooks:
	uv run pre-commit install

# Build the package, install it into new environments and import it (scripts/check_package.sh). No keys, no model.
package-check:
	docker compose run --rm --no-deps $(NO_KEYS) featherweight sh scripts/check_package.sh

# Real model calls, which cost money: one set of tests on Gemini, Claude and OpenAI (keys in .env; a provider without a key
# is skipped). One provider: `make e2e ARGS="-k claude"`.
e2e:
	docker compose run --rm --no-deps featherweight pytest -m e2e -s -v $(ARGS)

# Learn, fill the form and generate (real Gemini calls). E.g. `make pipeline ARGS="examples/doclearn/samples/project_proposals --category project_proposals"`;
# see `make pipeline ARGS=--help`. Output folders go to ./runs.
pipeline:
	docker compose run --rm --no-deps featherweight python -m doclearn.cli $(ARGS)

# An agent that uses skills (real Gemini calls). `make example-skills ARGS="your request"` for your own request.
example-skills:
	docker compose run --rm --no-deps featherweight python examples/skills/agent.py $(ARGS)

# An agent that launches other agents (real Gemini calls). `make example-launching ARGS="your request"` for your own request.
example-launching:
	docker compose run --rm --no-deps featherweight python examples/launching/agent.py $(ARGS)

# An agent that uses MCP tools: GitHub's MCP server (real Gemini and GitHub calls; needs GITHUB_TOKEN in .env, see examples/mcp).
# `make example-mcp ARGS="your question"` for your own question.
example-mcp:
	docker compose run --rm --no-deps featherweight python examples/mcp/agent.py $(ARGS)

# Resuming a job: a pipeline that crashes halfway and a second run that reuses the first half (real Claude Haiku calls; needs
# ANTHROPIC_API_KEY in .env, see examples/resume).
example-resume:
	docker compose run --rm --no-deps featherweight python examples/resume/agent.py $(ARGS)

# Writing a result store and checking it for conformance (no model, no key; see examples/results).
example-results:
	docker compose run --rm --no-deps featherweight python examples/results/store.py

# Submit a job and run a worker for it (no model, no key; see examples/jobs).
example-jobs:
	docker compose run --rm --no-deps featherweight python examples/jobs/run.py

# Kill a worker in the middle of a job and watch another take it over (no model, no key; see examples/jobs).
example-takeover:
	docker compose run --rm --no-deps featherweight python examples/jobs/takeover.py

# Run a job and print its trace (no model, no key; see examples/observability).
example-observability:
	docker compose run --rm --no-deps featherweight python examples/observability/trace.py

# A chat agent that starts a background job and is woken when it is done (real Claude Haiku calls; needs ANTHROPIC_API_KEY, see examples/background).
example-background:
	docker compose run --rm --no-deps featherweight python examples/background/session.py

# The book's code runs in a container of its own (docs/book/code): `make book-build`, then `make book-chapter N=1-2`, `make book-run`, `make book-chat`.
book-build:
	$(MAKE) -C docs/book/code build

book-chapter:
	$(MAKE) -C docs/book/code chapter N=$(N)

book-run:
	$(MAKE) -C docs/book/code run

book-chat:
	$(MAKE) -C docs/book/code chat

book-shell:
	$(MAKE) -C docs/book/code shell

# A chat in the terminal with a streaming agent (real Claude Haiku calls; needs ANTHROPIC_API_KEY in .env, see examples/chat).
example-chat:
	docker compose run --rm --no-deps featherweight python examples/chat/cli.py

# The same agent behind FastAPI on http://localhost:8000: AG-UI at /agui, the Vercel AI SDK at /vercel.
example-chat-api:
	docker compose run --rm --no-deps -p 8000:8000 featherweight uvicorn --app-dir examples/chat api:app --host 0.0.0.0

# Ask Claude about a file (an image or a PDF; real Claude Haiku call): `make example-chat-attach FILE=photo.png Q="What is in this picture?"`.
example-chat-attach:
	@test -n "$(FILE)" -a -n "$(Q)" || { echo 'usage: make example-chat-attach FILE=path/in/the/project.png Q="your question"'; exit 1; }
	docker compose run --rm --no-deps featherweight python examples/chat/attach.py "$(FILE)" "$(Q)"

shell:
	docker compose exec featherweight bash
