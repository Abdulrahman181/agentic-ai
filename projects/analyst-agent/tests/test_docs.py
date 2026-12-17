from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = sorted([ROOT / "README.md", *(ROOT / "docs").glob("*.md")])
REFERENCE = re.compile(r"`(?:tests/)?(test_[a-z0-9_]+\.py)::([A-Za-z0-9_*]+)`")
FILE_LINK = re.compile(r"`((?:docs|deploy|src|tests|data|benchmarks)/[A-Za-z0-9_./\-]+\.[a-z]+)`")


def defined_tests(filename: str) -> set[str]:
    source = (ROOT / "tests" / filename).read_text(encoding="utf-8")
    return set(re.findall(r"^(?:async\s+)?def (test_[A-Za-z0-9_]+)", source, flags=re.M))


def references() -> list[tuple[str, str, str]]:
    found = []
    for doc in DOCS:
        for filename, name in REFERENCE.findall(doc.read_text(encoding="utf-8")):
            found.append((doc.name, filename, name))
    return found


def test_the_docs_reference_tests():
    assert len(references()) >= 40


@pytest.mark.parametrize(("doc", "filename", "name"), references())
def test_every_test_named_in_the_docs_exists(doc, filename, name):
    assert (ROOT / "tests" / filename).is_file(), f"{doc}: {filename} is missing"
    tests = defined_tests(filename)
    if name.endswith("*"):
        matching = [t for t in tests if t.startswith(name[:-1])]
        assert matching, f"{doc}: no test matches {filename}::{name}"
    else:
        assert name in tests, f"{doc}: {filename}::{name} does not exist"


def test_every_file_path_named_in_the_docs_exists():
    missing = []
    for doc in DOCS:
        for path in FILE_LINK.findall(doc.read_text(encoding="utf-8")):
            if "*" in path:
                continue
            if not (ROOT / path).exists():
                missing.append(f"{doc.name}: {path}")
    gitignored = {"deploy/pricing.yaml", "deploy/metrics_token"}
    assert not [m for m in missing if m.split(": ", 1)[1] not in gitignored], missing
