"""Which tests a pull request runs (`scripts/ci_scope.py`, TESTING.md)."""

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("ci_scope", ROOT / "scripts" / "ci_scope.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_scope = load()


@pytest.mark.parametrize(
    "changed",
    [
        ["README.md"],
        ["docs/specs/runner.md", "docs/assets/test-map.svg"],
        ["docs/recipes/new.md", "skills/featherweight/references/recipes.md"],
    ],
)
def test_a_change_of_documentation_only_runs_the_docs_tests(changed):
    assert ci_scope.scope(changed) == "docs"


@pytest.mark.parametrize(
    "path",
    [
        "src/featherweight/runner.py",
        "tests/test_runner.py",
        "tests/data/page.md",
        "scripts/build_skill.py",
        "docs/book/code/5-1/app.py",
        "docs/assets/site.css",
        "examples/skills/meeting-notes/SKILL.md",
        "src/featherweight/notes.md",
        "skills/featherweight/app/main.py",
        "mkdocs.yml",
        "pyproject.toml",
        "uv.lock",
        "Makefile",
        ".github/workflows/test.yml",
    ],
)
def test_any_other_change_runs_every_test_also_next_to_documentation(path):
    assert ci_scope.scope(["README.md", path]) == "all"


def test_an_empty_list_of_changes_runs_every_test():
    assert ci_scope.scope([]) == "all"


def test_every_test_that_reads_the_documentation_is_among_the_docs_tests():
    reads = re.compile(r'(?:ROOT|parent\.parent)\s*/\s*"(?:docs|skills|README|AGENTS|CHANGELOG|TESTING|CONTRIBUTING)')
    listed = set(ci_scope.files())
    assert all((ROOT / file).is_file() for file in listed)
    left_out = [
        path.name
        for path in (ROOT / "tests").glob("test_*.py")
        if path.name != Path(__file__).name and reads.search(path.read_text()) and f"tests/{path.name}" not in listed
    ]
    assert not left_out, f"add them to DOCS_TESTS in scripts/ci_scope.py: {left_out}"


def test_the_workflow_runs_every_test_unless_the_scope_says_docs():
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / "test.yml").read_text())["jobs"]["test"]["steps"]
    when = {step.get("run", ""): step.get("if", "") for step in steps}
    # `!= 'docs'`, so that a scope that was not worked out runs everything
    assert when["make coverage"] == "github.event_name == 'pull_request' && steps.scope.outputs.tests != 'docs'"
    assert when["make test-docs"] == "github.event_name == 'pull_request' && steps.scope.outputs.tests == 'docs'"
