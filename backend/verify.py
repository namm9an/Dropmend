"""Run closed-loop recovery or cumulative checks and preserve one report per attempt."""

import argparse
import hashlib
import json
import os
import platform
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest

from tests.generators import GENERATORS

ROOT = Path(__file__).resolve().parent
TESTS = ROOT / "tests"


def digest(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()


def revision() -> str:
    files = [
        ROOT / name
        for name in (
            "pyproject.toml",
            "uv.lock",
            ".python-version",
            "verify.py",
            "../.gitignore",
            "../.gitattributes",
            "../.github/workflows/backend.yml",
            "../.env.example",
        )
    ]
    for base in (TESTS, ROOT / "src", ROOT / "migrations"):
        files.extend(
            f
            for f in base.rglob("*")
            if f.is_file()
            and "__pycache__" not in f.parts
            and TESTS / "fixtures" not in f.parents
        )
    manifest = {os.path.relpath(f, ROOT).replace(os.sep, "/"): digest(f) for f in files}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def check_fixtures(inputs: dict[str, bytes], expected: dict[str, str]) -> None:
    if not expected or inputs.keys() != expected.keys():
        raise ValueError("missing or unexpected fixture")
    for name, value in expected.items():
        if hashlib.sha256(inputs[name]).hexdigest() != value:
            raise ValueError(f"changed fixture {name}")


def grade(
    expected: list[str], report: dict[str, Any], revision: str, stage: str
) -> None:
    if not expected or len(set(expected)) != len(expected):
        raise ValueError("empty or duplicate inventory")
    if (
        report["revision"] != revision
        or report["stage"] != stage
        or report["exit_code"] != 0
    ):
        raise ValueError("stale, failed or wrong stage")
    for key in ("discovered", "executed", "passed"):
        if sorted(report[key]) != sorted(expected):
            raise ValueError(f"{key} differs from required tests")


def read_report(path: Path, expected: list[str], revision: str, stage: str) -> None:
    report = json.loads(path.read_bytes())
    grade(expected, report, revision, stage)
    xml = path.with_name("test-results.xml")
    if digest(xml) != report["junit_sha256"]:
        raise ValueError("changed test results")
    suites = ElementTree.parse(xml).findall("./testsuite")
    if (
        len(suites) != 1
        or suites[0].get("tests") != str(len(expected))
        or any(suites[0].get(k) != "0" for k in ("failures", "errors", "skipped"))
    ):
        raise ValueError("JUnit suite totals disagree")
    cases = suites[0].findall("./testcase")
    ids = [
        case.attrib["classname"].replace(".", "/") + ".py::" + case.attrib["name"]
        for case in cases
    ]
    if sorted(ids) != sorted(expected) or any(len(case) for case in cases):
        raise ValueError("JUnit cases differ from required passes")


class Inventory:
    def __init__(self) -> None:
        self.discovered: list[str] = []
        self.executed: list[str] = []
        self.passed: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.discovered = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call":
            self.executed.append(report.nodeid)
            if report.passed and not hasattr(report, "wasxfail"):
                self.passed.append(report.nodeid)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["A", "B"])
    stage = parser.parse_args().stage
    os.chdir(ROOT)
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    inventory = json.loads((TESTS / "p0.json").read_bytes())
    operations = json.loads((TESTS / "p1.json").read_bytes())["expected"]
    simulation = json.loads((TESTS / "p2.json").read_bytes())["expected"]
    planning = json.loads((TESTS / "p3.json").read_bytes())["expected"]
    current = json.loads((TESTS / "p4.json").read_bytes())["expected"]
    if (
        not inventory["expected"]
        or not operations
        or not simulation
        or not planning
        or not current
    ):
        raise ValueError("empty required suite")
    targets = (
        sorted({name.split("::")[0] for name in current}) if stage == "A" else ["tests"]
    )
    inventory["expected"] = (
        current
        if stage == "A"
        else inventory["expected"] + operations + simulation + planning + current
    )
    check_fixtures(
        {name: build() for name, build in GENERATORS.items()}, inventory["fixtures"]
    )
    rev = revision()
    run = stage + datetime.now(timezone.utc).strftime("-%Y%m%dT%H%M%S%fZ")
    out = ROOT.parent / "evidence" / "P4" / rev / run
    out.mkdir(parents=True)
    tracker = Inventory()
    args = [
        "-q",
        "--cache-clear",
        *targets,
        "--junitxml=" + str(out / "test-results.xml"),
    ]
    code = pytest.main(args, plugins=[tracker])
    report = dict(
        **inventory,
        **vars(tracker),
        revision=rev,
        stage=stage,
        exit_code=int(code),
        junit_sha256=digest(out / "test-results.xml"),
        command=["python", "verify.py", stage],
        mode="synthetic",
        python=platform.python_version(),
        platform=platform.platform(),
        versions={
            p: version(p)
            for p in (
                "pytest",
                "pydantic",
                "ruff",
                "mypy",
                "hypothesis",
                "ortools",
                "sqlalchemy",
                "psycopg",
                "alembic",
                "fastapi",
                "httpx",
            )
        },
    )
    path = out / "manifest.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(path)
    read_report(path, inventory["expected"], revision(), stage)
    summary = {
        "revision": rev,
        "suite": "closed-loop" if stage == "A" else "cumulative",
        "passed": len(tracker.passed),
        "failed": 0,
        "skipped": 0,
        "python": platform.python_version(),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
