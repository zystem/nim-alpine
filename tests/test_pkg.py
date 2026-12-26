"""Tests of tools/pkg.py (no network, no build: the outside is replaced)."""
import hashlib
import struct
import sys
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import pkg  # noqa: E402


def never(*_):
    raise AssertionError("must not be asked")


def test_listed_versions_ignores_comments_and_junk():
    assert pkg.listed_versions("# c\n2.4.2\n\n 2.2.12 \nx\n2.4\n") == ["2.4.2", "2.2.12"]


def test_plan_input_wins_and_is_checked():
    assert pkg.plan("2.4.2", ["2.2.12"], "2.4.2", never) == ["2.4.2"]
    with pytest.raises(SystemExit):
        pkg.plan("2.4.2; rm", [], "", never)


def test_plan_builds_what_has_no_release_sorted_by_number():
    done = {"2.2.12"}
    assert pkg.plan("", ["2.2.12", "2.4.2", "2.10.0"], "2.4.2", lambda v: v in done) == ["2.4.2", "2.10.0"]


def test_nfpm_config_has_tree_and_links():
    text = pkg.nfpm_config("2.4.2", "arm64", "/w/tree")
    assert "arch: arm64" in text and "version: 2.4.2" in text
    assert "src: /w/tree\n    dst: /opt/nim\n    type: tree" in text
    for tool in pkg.TOOLS:
        assert f"src: /opt/nim/bin/{tool}\n    dst: /usr/bin/{tool}\n    type: symlink" in text
    assert "depends: [gcc]" in text
    assert f"release: {pkg.PKG_RELEASE}" in text
    assert "deb:\n    recommends: [git, ca-certificates, libpcre3]" in text
    assert "rpm:\n    recommends: [git, ca-certificates, pcre]" in text


def test_nfpm_config_refuses_bad_input():
    with pytest.raises(SystemExit):
        pkg.nfpm_config("2.4", "amd64", "/t")
    with pytest.raises(SystemExit):
        pkg.nfpm_config("2.4.2", "riscv", "/t")


def test_png_is_valid():
    data = pkg.png(8)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, kinds = 8, []
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        body = data[pos + 4:pos + 8 + length]
        (crc,) = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])
        assert zlib.crc32(body) == crc
        kinds.append(body[:4])
        pos += 12 + length
    assert kinds == [b"IHDR", b"IDAT", b"IEND"]


def fake_tree(root):
    for tool in pkg.TOOLS:
        (root / "bin").mkdir(parents=True, exist_ok=True)
        (root / "bin" / tool).write_text("x")
    for d in ("config", "lib", "compiler", "csources_v2"):
        (root / d).mkdir(exist_ok=True)
        (root / d / "f").write_text("x")
    (root / "copying.txt").write_text("x")
    (root / "bin" / "nim_dbg").write_text("x")


def test_stage_keeps_the_listed_parts_only(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    src.mkdir()
    fake_tree(src)
    pkg.stage(src, dest)
    assert sorted(p.name for p in dest.iterdir()) == sorted(pkg.KEEP)
    assert not (dest / "bin" / "nim_dbg").exists()


def test_stage_refuses_a_tree_without_a_tool(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    fake_tree(src)
    (src / "bin" / "nimble").unlink()
    with pytest.raises(SystemExit):
        pkg.stage(src, tmp_path / "dest")


def test_appdir_has_what_the_format_wants(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    fake_tree(tree)
    app = pkg.make_appdir(tree, tmp_path / "AppDir")
    assert (app / "AppRun").stat().st_mode & 0o111
    assert (app / "nim.desktop").read_text().startswith("[Desktop Entry]")
    assert (app / "nim.png").read_bytes()[:4] == b"\x89PNG"
    assert (app / "usr/lib/nim/bin/nim").is_file()


def test_apprun_is_safe_shell():
    assert "set -eu" in pkg.APPRUN and '${APPDIR:?}' in pkg.APPRUN and 'basename --' in pkg.APPRUN


def test_download_refuses_a_wrong_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(pkg, "fetch", lambda url, headers=None: b"data")
    dest = tmp_path / "f"
    with pytest.raises(SystemExit):
        pkg.download("u", dest, "0" * 64)
    assert not dest.exists()
    pkg.download("u", dest, hashlib.sha256(b"data").hexdigest())
    assert dest.read_bytes() == b"data"


def test_download_refuses_a_bad_digest_text(tmp_path):
    with pytest.raises(SystemExit):
        pkg.download("u", tmp_path / "f", "abc")


def test_pinned_tool_digests_look_right():
    for table in (pkg.NFPM, pkg.APPIMAGETOOL):
        assert set(table) == set(pkg.ARCHES)
        assert all(pkg.SHA256_RE.match(v[1]) for v in table.values())


def test_sums(tmp_path):
    (tmp_path / "b").write_bytes(b"2")
    (tmp_path / "a").write_bytes(b"1")
    pkg.cmd_sums(type("A", (), {"out": tmp_path})())
    lines = (tmp_path / "SHA256SUMS").read_text().splitlines()
    assert lines == [f"{hashlib.sha256(b'1').hexdigest()}  a", f"{hashlib.sha256(b'2').hexdigest()}  b"]


def test_check_junit_for_missing_files(tmp_path):
    junit = tmp_path / "r.xml"
    args = type("A", (), {"version": "2.4.2", "out": tmp_path, "work": tmp_path / "w", "junit": junit})()
    assert pkg.cmd_check(args) == 1
    suite = ET.parse(junit).getroot()
    assert suite.get("failures") == "3" and suite.get("tests") == "3"


def test_bundle_is_copied_next_to_the_files(tmp_path):
    bundle = tmp_path / "b.json"
    bundle.write_text("{}")
    dist = tmp_path / "dist"
    dist.mkdir()
    pkg.cmd_bundle(type("A", (), {"bundle": bundle, "dir": dist, "version": "2.4.2"})())
    assert (dist / f"nim-2.4.2-r{pkg.PKG_RELEASE}.intoto.jsonl").read_text() == "{}"
    with pytest.raises(SystemExit):
        pkg.cmd_bundle(type("A", (), {"bundle": tmp_path / "none", "dir": dist, "version": "2.4.2"})())


def test_check_makes_the_folder_for_dpkg_deb(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / "nim_2.4.2-1_amd64.deb").write_bytes(b"x")
    seen = []

    def fake_run(cmd, **kw):
        seen.append(Path(cmd[-1]).is_dir())  # the folder must exist when dpkg-deb -x starts

    monkeypatch.setattr(pkg, "run", fake_run)
    monkeypatch.setattr(pkg, "check_one", lambda name, cmd, version: (name, True, ""))
    args = type("A", (), {"version": "2.4.2", "out": out, "work": tmp_path / "w" / "check", "junit": None})()
    pkg.cmd_check(args)
    assert seen == [True]


def test_release_tag_has_the_release_number():
    assert pkg.release_tag("2.4.2") == f"nim-2.4.2-r{pkg.PKG_RELEASE}"
