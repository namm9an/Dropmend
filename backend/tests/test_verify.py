import json

import pytest

from verify import check_fixtures, digest, grade, read_report

GOOD = {
    "revision": "abc",
    "stage": "A",
    "discovered": ["x"],
    "executed": ["x"],
    "passed": ["x"],
    "exit_code": 0,
}


def test_c52_inventory():
    grade(["x"], GOOD, "abc", "A")
    for field in ("discovered", "executed", "passed"):
        for bad in ([], ["y"], ["x", "x"]):
            with pytest.raises(ValueError):
                grade(["x"], {**GOOD, field: bad}, "abc", "A")
    with pytest.raises(ValueError):
        grade([], dict(GOOD, discovered=[], executed=[], passed=[]), "abc", "A")
    with pytest.raises(ValueError):
        grade(["x"], dict(GOOD, exit_code=1), "abc", "A")


def test_c52_incomplete_xml(tmp_path):
    path = tmp_path / "manifest.json"
    results = tmp_path / "test-results.xml"
    case = '<testcase classname="tests.test_sample" name="test_x"/>'
    expected = ["tests/test_sample.py::test_x"]
    valid = dict(GOOD, discovered=expected, executed=expected, passed=expected)
    for rows in (
        "",
        case + case,
        case.replace("test_x", "test_y"),
        case.replace("/>", "><skipped/></testcase>"),
    ):
        results.write_text(
            f'<testsuites><testsuite tests="1" errors="0" failures="0" skipped="0">{rows}</testsuite></testsuites>'
        )
        path.write_text(json.dumps({**valid, "junit_sha256": digest(results)}))
        with pytest.raises(ValueError, match="JUnit"):
            read_report(path, expected, "abc", "A")


def test_c52_reports(tmp_path):
    path = tmp_path / "manifest.json"
    with pytest.raises(FileNotFoundError):
        read_report(path, ["x"], "abc", "A")
    path.write_text(json.dumps(GOOD))
    with pytest.raises(FileNotFoundError):
        read_report(path, ["x"], "abc", "A")
    results = tmp_path / "test-results.xml"
    results.write_text(
        '<testsuites><testsuite tests="1" errors="0" failures="0" skipped="0"><testcase classname="tests.test_sample" name="test_x"/></testsuite></testsuites>'
    )
    expected = ["tests/test_sample.py::test_x"]
    valid = dict(GOOD, discovered=expected, executed=expected, passed=expected)
    path.write_text(json.dumps({**valid, "junit_sha256": digest(results)}))
    read_report(path, expected, "abc", "A")
    for rev, stage in [("zzz", "A"), ("abc", "B")]:
        with pytest.raises(ValueError):
            read_report(path, expected, rev, stage)


def test_c52_fixture():
    expected = {"x.json": "0" * 64}
    with pytest.raises(ValueError, match="missing"):
        check_fixtures({}, expected)
    with pytest.raises(ValueError, match="changed"):
        check_fixtures({"x.json": b"{}"}, expected)
    with pytest.raises(ValueError):
        check_fixtures({}, {})
