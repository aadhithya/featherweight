"""Which tests a pull request needs (TESTING.md). A change of documentation only runs the tests that read the documentation;
any other change runs all of them, with coverage.

    git diff --name-only --no-renames BASE HEAD | python3 scripts/ci_scope.py   # prints tests=docs or tests=all
    python3 scripts/ci_scope.py files                                           # the test files that read the documentation
"""

import sys

# The test files that read the documentation, without `test_` and `.py`. tests/test_ci_scope.py looks for ones left out.
DOCS_TESTS = (
    "book book_code book_chapters recipes recipes_platform skill_package docs_site docs_terms migration_doc no_old_names "
    "config report release"
).split()

IMAGES = (".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")


def is_documentation(path: str) -> bool:
    """A markdown page of the root, `docs/` or `skills/`, or an image of `docs/assets/`. Anything else is not: the code under
    `docs/book/code/` is run by the tests, and the markdown of `examples/` and `tests/` is an input to them."""
    if path.startswith("docs/book/code/"):
        return False
    if path.startswith("docs/assets/"):
        return path.endswith(IMAGES)
    return path.endswith(".md") and ("/" not in path or path.startswith(("docs/", "skills/")))


def scope(changed: list[str]) -> str:
    """`docs` if every changed path is documentation. `all` otherwise, and when nothing is listed, as that is not expected."""
    return "docs" if changed and all(is_documentation(path) for path in changed) else "all"


def files() -> list[str]:
    return [f"tests/test_{name}.py" for name in DOCS_TESTS]


if __name__ == "__main__":
    match sys.argv[1:]:
        case []:
            print(f"tests={scope([line.strip() for line in sys.stdin if line.strip()])}")
        case ["files"]:
            print(" ".join(files()))
        case _:
            raise SystemExit(__doc__)
