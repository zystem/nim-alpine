"""Tests of tools/mirror.py; crane is replaced by a fake that keeps a dict of tags."""
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import mirror  # noqa: E402

D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64


def test_parse_ok():
    text = f"# c\n\n2.4.0 {D1}  # trailing\n2.4.1 {D2}\n"
    assert mirror.parse_list(text) == [("2.4.0", D1), ("2.4.1", D2)]


@pytest.mark.parametrize("text", [
    "2.4.0\n", f"2.4.0 {D1} x\n", "2.4.0 sha256:e35e49da\n", f"-x {D1}\n", f"2.4.0 {D1}\n2.4.0 {D2}\n",
])
def test_parse_refuses(text):
    with pytest.raises(ValueError):
        mirror.parse_list(text)


class Fake:
    """dest tag -> digest; a copy sets it, unless `break_copy` makes it land on another digest."""

    def __init__(self, dest=None, upstream=None, fail_copy=False, wrong_digest=False):
        self.tags = dict(dest or {})
        self.up = dict(upstream or {})
        self.fail_copy, self.wrong_digest, self.copies = fail_copy, wrong_digest, 0

    def __call__(self, crane, args):
        assert args[1] == "--"
        if args[0] == "digest":
            ref = args[2]
            table = self.up if ref.startswith(mirror.SOURCE) else self.tags
            key = ref.rsplit(":", 1)[1]
            return (0, table[key], "") if key in table else (1, "", "not found")
        if args[0] == "copy":
            self.copies += 1
            if self.fail_copy:
                return 1, "", "denied"
            digest = args[2].split("@", 1)[1]
            self.tags[args[3].rsplit(":", 1)[1]] = D2 if self.wrong_digest else digest
            return 0, "", ""
        raise AssertionError(args)


def run(monkeypatch, tmp_path, fake, listed=f"2.4.0 {D1}\n"):
    monkeypatch.setattr(mirror, "run_crane", fake)
    lst, xml = tmp_path / "mirror.txt", tmp_path / "out.xml"
    lst.write_text(listed)
    code = mirror.main(["--file", str(lst), "--owner", "Zystem", "--junit", str(xml), "--crane", "crane"])
    return code, ET.parse(xml).getroot()


def test_copies_missing_tag(monkeypatch, tmp_path):
    fake = Fake(upstream={"2.4.0": D1})
    code, root = run(monkeypatch, tmp_path, fake)
    assert code == 0 and fake.tags == {"2.4.0": D1} and fake.copies == 1
    assert root.get("tests") == "1" and root.get("failures") == "0"


def test_present_tag_is_not_copied(monkeypatch, tmp_path):
    fake = Fake(dest={"2.4.0": D1}, upstream={"2.4.0": D1})
    code, _ = run(monkeypatch, tmp_path, fake)
    assert code == 0 and fake.copies == 0


def test_changed_tag_is_put_back(monkeypatch, tmp_path):
    fake = Fake(dest={"2.4.0": D2}, upstream={"2.4.0": D1})
    code, _ = run(monkeypatch, tmp_path, fake)
    assert code == 0 and fake.tags["2.4.0"] == D1 and fake.copies == 1


def test_upstream_tag_moved_is_a_note_not_a_failure(monkeypatch, tmp_path):
    fake = Fake(dest={"2.4.0": D1}, upstream={"2.4.0": D2})
    code, root = run(monkeypatch, tmp_path, fake)
    assert code == 0
    assert "now points at" in root.find("testcase/system-out").text


def test_failed_copy_is_a_failure(monkeypatch, tmp_path):
    code, root = run(monkeypatch, tmp_path, Fake(fail_copy=True))
    assert code == 1 and root.get("failures") == "1"
    assert root.find("testcase/failure") is not None


def test_digest_that_differs_after_copy_is_a_failure(monkeypatch, tmp_path):
    code, root = run(monkeypatch, tmp_path, Fake(wrong_digest=True))
    assert code == 1 and "expected" in root.find("testcase/failure").get("message")


def test_empty_list_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(mirror, "run_crane", Fake())
    lst = tmp_path / "mirror.txt"
    lst.write_text("# nothing\n")
    assert mirror.main(["--file", str(lst), "--owner", "x", "--crane", "crane"]) == 2


def test_parse_file_watch_lines():
    entries, globs = mirror.parse_file(f"watch 2.4.*\n2.4.0 {D1}\n")
    assert entries == [("2.4.0", D1)] and globs == ["2.4.*"]
    with pytest.raises(ValueError):
        mirror.parse_file("watch\n")
    with pytest.raises(ValueError):
        mirror.parse_file("watch 2.4.* x\n")
    with pytest.raises(ValueError):
        mirror.parse_file("watch $(x)\n")


def test_new_tags_only_versions_matching_and_unlisted():
    up = ["2.4.0", "2.4.2", "2.4.4", "2.4.4-alpine", "2.2.8", "latest", "2.4.10", "2.4.2-slim"]
    assert mirror.new_tags(up, ["2.4.*"], [("2.4.0", D1)]) == ["2.4.2", "2.4.4", "2.4.10"]
    assert mirror.new_tags(up, [], []) == []


def test_run_copies_new_versions_and_proposes_them(monkeypatch, tmp_path):
    fake = Fake(upstream={"2.4.0": D1, "2.4.2": D2})
    inner = fake.__call__

    def with_ls(crane, args):
        return (0, "2.4.0\n2.4.2\nlatest", "") if args[0] == "ls" else inner(crane, args)

    monkeypatch.setattr(mirror, "run_crane", with_ls)
    lst, new, xml = tmp_path / "m.txt", tmp_path / "new.txt", tmp_path / "o.xml"
    lst.write_text(f"watch 2.4.*\n2.4.0 {D1}\n")
    code = mirror.main(["--file", str(lst), "--owner", "o", "--junit", str(xml), "--propose", str(new), "--crane", "c"])
    assert code == 0
    assert new.read_text() == f"2.4.2 {D2}\n"
    assert fake.tags["2.4.2"] == D2


def test_add_lines_keeps_the_text():
    assert mirror.add_lines("# c\nwatch 2.4.*", [("2.4.2", D2)]) == f"# c\nwatch 2.4.*\n2.4.2 {D2}\n"


class Done:
    def __init__(self, code=0):
        self.returncode, self.stdout, self.stderr = code, "", ""


def pr_args(tmp_path):
    lst, new = tmp_path / "m.txt", tmp_path / "new.txt"
    lst.write_text(f"watch 2.4.*\n2.4.0 {D1}\n")
    new.write_text(f"2.4.2 {D2}\n")
    return lst, ["--file", str(lst), "--new", str(new)]


def test_pr_is_not_made_twice(monkeypatch, tmp_path):
    lst, args = pr_args(tmp_path)
    calls = []
    monkeypatch.setattr(mirror, "run_prog", lambda cmd: calls.append(cmd) or Done(0))  # the branch exists
    assert mirror.cmd_pr(args) == 0
    assert [c[1] for c in calls] == ["ls-remote"]
    assert "2.4.2" not in lst.read_text()


def test_pr_is_made_when_the_branch_is_missing(monkeypatch, tmp_path):
    lst, args = pr_args(tmp_path)
    calls = []
    monkeypatch.setattr(mirror, "run_prog", lambda cmd: calls.append(cmd) or Done(2 if cmd[1] == "ls-remote" else 0))
    assert mirror.cmd_pr(args) == 0
    assert [c[1] for c in calls][:2] == ["ls-remote", "switch"] and calls[-1][:3] == ["gh", "pr", "create"]
    assert f"2.4.2 {D2}" in lst.read_text()


def test_pr_stops_when_ls_remote_fails(monkeypatch, tmp_path):
    _, args = pr_args(tmp_path)
    monkeypatch.setattr(mirror, "run_prog", lambda cmd: Done(128))
    with pytest.raises(RuntimeError):
        mirror.cmd_pr(args)
