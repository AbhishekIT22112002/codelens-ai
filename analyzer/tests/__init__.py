"""Test suite for the standalone CodeLens analyzer package.

The suite runs with **no network access** and no external binaries. Anything that needs a
static-analysis tool asserts the tool reports itself unavailable rather than failing, and
anything that needs a tree-sitter grammar is skipped when the wheel is absent.

Golden inputs live in ``tests/fixtures/sample_repo`` — a miniature repository that is
parsed but never imported or executed. ``conftest.py`` keeps pytest from collecting it.
"""
