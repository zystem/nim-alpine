"""Tests of tools/ci.py (no network, no docker: the outside is replaced)."""
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import ci  # noqa: E402


def test_listed_versions_ignores_comments_and_junk():
    assert ci.listed_versions("# c\n2.2.12\n\n 2.4.0 \nnot-a-version\n2.4\n") == ["2.2.12", "2.4.0"]


def never(*_):
    raise AssertionError("must not be asked")


def test_plan_input_wins():
    assert ci.plan("workflow_dispatch", "2.4.0", "i", ["2.2.12"], "2.4.0", never) == ["2.4.0"]


def test_plan_input_is_checked():
    with pytest.raises(SystemExit):
        ci.plan("workflow_dispatch", "2.4.0; rm", "i", [], "", never)


def test_plan_push_builds_listed_only():
    assert ci.plan("push", "", "i", ["2.4.0", "2.2.12", "2.4.0"], "", never) == ["2.2.12", "2.4.0"]


def test_plan_schedule_builds_unpublished_listed_and_stable():
    done = {"2.2.12"}
    out = ci.plan("schedule", "", "i", ["2.2.12", "2.4.0"], "2.4.1", lambda _i, v: v in done)
    assert out == ["2.4.0", "2.4.1"]


def test_plan_sorts_by_number_not_text():
    assert ci.plan("push", "", "i", ["2.10.0", "2.9.0"], "", never) == ["2.9.0", "2.10.0"]


def test_plan_nothing_is_an_empty_list():
    assert ci.plan("schedule", "", "i", ["2.2.12"], "2.2.12", lambda *_: True) == []


def test_image_is_lower_case():
    assert ci.image_name("ghcr.io/Zystem/nim") == "ghcr.io/zystem/nim"


def test_source_refuses_a_bad_digest(monkeypatch, tmp_path):
    monkeypatch.setenv("VERSION", "2.4.0")
    monkeypatch.setenv("IMAGE", "ghcr.io/X/nim")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "o"))
    monkeypatch.setattr(ci, "fetch", lambda *_a, **_k: "nothex  nim.tar.xz")
    with pytest.raises(SystemExit):
        ci.cmd_source(None)
    monkeypatch.setattr(ci, "fetch", lambda *_a, **_k: "a" * 64 + "  nim-2.4.0.tar.xz\n")
    assert ci.cmd_source(None) == 0
    assert (tmp_path / "o").read_text() == f"sha={'a' * 64}\nimage=ghcr.io/x/nim\n"


def test_stable_must_be_a_version(monkeypatch):
    monkeypatch.setattr(ci, "fetch", lambda *_a, **_k: "<html>")
    with pytest.raises(SystemExit):
        ci.stable_version()
    monkeypatch.setattr(ci, "fetch", lambda *_a, **_k: "2.4.0\n")
    assert ci.stable_version() == "2.4.0"


def test_hub_has_wants_the_exact_tag(monkeypatch):
    body = {"results": [{"name": "2.2.12-alpine-slim"}]}
    monkeypatch.setattr(ci, "fetch", lambda *_a, **_k: json.dumps(body))
    assert not ci.hub_has("2.2.12")
    body["results"].append({"name": "2.2.12-alpine"})
    assert ci.hub_has("2.2.12")


def test_official_opens_one_issue_only(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("VERSIONS", json.dumps(["2.2.12", "2.4.0", "x; y"]))
    monkeypatch.setattr(ci, "hub_has", lambda v: True)
    monkeypatch.setattr(ci, "open_titles", lambda *_: {"nimlang/nim:2.4.0-alpine exists: use it"})
    made = []
    monkeypatch.setattr(ci, "create_issue", lambda repo, token, title, body: made.append(title))
    assert ci.cmd_official(None) == 0
    assert made == ["nimlang/nim:2.2.12-alpine exists: use it"]


def test_junit_of_smoke(tmp_path):
    out = tmp_path / "s.xml"
    ci.write_junit(out, [("a", True, "fine"), ("b", False, "boom")])
    root = ET.parse(out).getroot()
    assert root.get("tests") == "2" and root.get("failures") == "1"
    assert root.find("testcase[@name='b']/failure").text == "boom"
