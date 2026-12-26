#!/usr/bin/env python3
"""Packages of the Nim compiler and nimble: deb, rpm and AppImage (see .github/workflows/packages.yml).

Steps: plan, build, check, sums. Programs are started with an argument list, never through a shell.
The tree that goes into the packages is built from the source archive of the release, checked against
the digest that nim-lang.org publishes, the same way as in the Dockerfile (but on glibc, not on musl).
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TIMEOUT = 3600
USER_AGENT = "nim-pkg-ci"
ARCHES = ("amd64", "arm64")
TOOLS = ("nim", "nimble", "nimgrep", "nimpretty", "nimsuggest")
PKG_RELEASE = 2                      # the release number of the packages of one Nim version; raise it for a change of the packaging
PREFIX = "/opt/nim"                  # where the packages put the tree
KEEP = ("bin", "config", "lib", "compiler", "copying.txt")  # of the built tree; nim finds lib/ and config/ from bin/
# Tools that run in the build, by version and SHA-256 (from the release pages of the projects).
NFPM_VERSION = "2.49.2"
NFPM = {
    "amd64": ("nfpm_%s_Linux_x86_64.tar.gz" % NFPM_VERSION, "494554fc9105c0bcea5c5e8e6cb9b4ac155ff5b22f27501c9e9e8d8803ca1c15"),
    "arm64": ("nfpm_%s_Linux_arm64.tar.gz" % NFPM_VERSION, "c8fbda66464c76d0dff238ac6edbca5d818c14b333a10611f7dd9a492b7cefde"),
}
APPIMAGETOOL_VERSION = "1.9.1"
APPIMAGETOOL = {
    "amd64": ("appimagetool-x86_64.AppImage", "ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0", "x86_64"),
    "arm64": ("appimagetool-aarch64.AppImage", "f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158", "aarch64"),
}
RPM_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}


def need(name):
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"{name} must be set")
    return value


def fetch(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url, dest, sha256):
    """Download url to dest and refuse it unless its SHA-256 is the given one."""
    if not SHA256_RE.match(sha256):
        raise SystemExit(f"not a SHA-256: {sha256!r}")
    Path(dest).write_bytes(fetch(url))
    got = sha256_of(dest)
    if got != sha256:
        Path(dest).unlink()
        raise SystemExit(f"{url}: SHA-256 is {got}, expected {sha256}")


def run(cmd, **kw):
    """Run a program with an argument list; a bad exit code stops the build."""
    print("+", " ".join(str(c) for c in cmd), flush=True)
    done = subprocess.run([str(c) for c in cmd], timeout=TIMEOUT, check=False, **kw)
    if done.returncode != 0:
        raise SystemExit(f"{cmd[0]} failed with {done.returncode}")


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def listed_versions(text):
    """Versions of packages.txt: lines that are exactly x.y.z (comments and blanks are ignored)."""
    return [line.strip() for line in text.splitlines() if VERSION_RE.match(line.strip())]


def plan(requested, listed, stable, has_release):
    """Return the versions to build: the requested one, or the listed ones and the stable one that have no release."""
    if requested:
        if not VERSION_RE.match(requested):
            raise SystemExit(f"not a version: {requested}")
        return [requested]
    return sorted({v for v in [*listed, stable] if v and not has_release(v)}, key=version_key)


def release_tag(version):
    """The tag of the release of the packages: nim-<version>-r<release number> (nim-<version> alone was release 1)."""
    return f"nim-{version}-r{PKG_RELEASE}"


def release_exists(repo, version, token):
    """True when the release of the packages of this version exists. Only a 404 means no; any other failure stops the run."""
    url = f"https://api.github.com/repos/{repo}/releases/tags/{release_tag(version)}"
    try:
        fetch(url, {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        return True
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return False
        raise


def cmd_plan(_args):
    repo, token = need("GITHUB_REPOSITORY"), need("GH_TOKEN")
    requested = os.environ.get("INPUT_VERSION", "").strip()
    stable = "" if requested else "".join(fetch("https://nim-lang.org/channels/stable").decode().split())
    if stable and not VERSION_RE.match(stable):
        raise SystemExit(f"the stable channel says {stable!r}")
    listed = listed_versions(Path("packages.txt").read_text(encoding="utf-8"))
    todo = plan(requested, listed, stable, lambda v: release_exists(repo, v, token))
    print(f"to build: {todo}")
    with open(need("GITHUB_OUTPUT"), "a", encoding="utf-8") as out:
        out.write(f"versions={json.dumps(todo)}\n")
    return 0


# ---- the tree ---------------------------------------------------------------------------------

def build_tree(version, work):
    """Build Nim from the source archive in work; return the folder of the built tree."""
    work = Path(work)
    archive = work / "nim.tar.xz"
    digest = fetch(f"https://nim-lang.org/download/nim-{version}.tar.xz.sha256").decode().split()
    if not digest:
        raise SystemExit(f"no digest of nim-{version}.tar.xz")
    download(f"https://nim-lang.org/download/nim-{version}.tar.xz", archive, digest[0])
    with tarfile.open(archive) as tar:
        tar.extractall(work, filter="data")
    src = work / f"nim-{version}"
    run(["sh", "build.sh"], cwd=src)
    run([src / "bin" / "nim", "c", "koch"], cwd=src)
    run([src / "koch", "boot", "-d:release"], cwd=src)
    run([src / "koch", "tools", "-d:release"], cwd=src)
    return src


def stage(src, dest):
    """Copy what a user needs from the built tree to dest (the tree that goes to PREFIX)."""
    dest = Path(dest)
    for name in KEEP:
        source = Path(src) / name
        if not source.exists():
            raise SystemExit(f"the built tree has no {name}")
        if source.is_dir():
            shutil.copytree(source, dest / name, symlinks=True)
        else:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest / name)
    for tool in TOOLS:
        if not (dest / "bin" / tool).is_file():
            raise SystemExit(f"the built tree has no bin/{tool}")
    for junk in ("bin/nim_dbg",):
        (dest / junk).unlink(missing_ok=True)


# ---- deb and rpm (nfpm) -----------------------------------------------------------------------

def nfpm_config(version, arch, tree):
    """The nfpm configuration (YAML written by hand: the values are checked, no library is needed)."""
    if not VERSION_RE.match(version) or arch not in ARCHES:
        raise SystemExit(f"bad version or arch: {version} {arch}")
    lines = [
        "name: nim",
        f"arch: {arch}",
        "platform: linux",
        f"version: {version}",
        f"release: {PKG_RELEASE}",
        "section: devel",
        "maintainer: zystem <noreply@users.noreply.github.com>",
        "description: |",
        "  Nim compiler and nimble, built from the source archive of the release.",
        "  The compiler produces C and needs a C compiler (gcc or clang).",
        "homepage: https://nim-lang.org",
        "license: MIT",
        "depends: [gcc]",
        "recommends: [git, ca-certificates]",
        # nimgrep and std/re load libpcre (version 1) at run time
        "overrides:",
        "  deb:",
        "    recommends: [git, ca-certificates, libpcre3]",
        "  rpm:",
        "    recommends: [git, ca-certificates, pcre]",
        "contents:",
        f"  - src: {tree}",
        f"    dst: {PREFIX}",
        "    type: tree",
    ]
    for tool in TOOLS:
        lines += [f"  - src: {PREFIX}/bin/{tool}", f"    dst: /usr/bin/{tool}", "    type: symlink"]
    return "\n".join(lines) + "\n"


# ---- AppImage ---------------------------------------------------------------------------------

APPRUN = """#!/bin/sh
# Start the tool that the AppImage was called by (a link named nimble, nimgrep, ...), nim otherwise.
set -eu
tool=$(basename -- "${ARGV0:-nim}")
case "$tool" in
  nim|nimble|nimgrep|nimpretty|nimsuggest) ;;
  *) tool=nim ;;
esac
exec "${APPDIR:?}/usr/lib/nim/bin/$tool" "$@"
"""

DESKTOP = """[Desktop Entry]
Type=Application
Name=Nim
Comment=Nim compiler and nimble
Exec=nim
Icon=nim
Terminal=true
Categories=Development;
"""


def png(size=64, rgb=(255, 233, 83)):
    """A small solid PNG (the format wants an icon; a real one can replace it)."""
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))
    row = b"\x00" + bytes(rgb) * size
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * size)) + chunk(b"IEND", b""))


def make_appdir(tree, appdir):
    appdir = Path(appdir)
    shutil.copytree(tree, appdir / "usr" / "lib" / "nim", symlinks=True)
    run_file = appdir / "AppRun"
    run_file.write_text(APPRUN, encoding="utf-8")
    run_file.chmod(0o755)
    (appdir / "nim.desktop").write_text(DESKTOP, encoding="utf-8")
    (appdir / "nim.png").write_bytes(png())
    return appdir


# ---- build ------------------------------------------------------------------------------------

def tool_download(table, arch, base_url, dest):
    name, sha = table[arch][0], table[arch][1]
    path = Path(dest) / name
    download(f"{base_url}/{name}", path, sha)
    return path


def cmd_build(args):
    version, arch = args.version, args.arch
    if not VERSION_RE.match(version) or arch not in ARCHES:
        raise SystemExit(f"bad version or arch: {version} {arch}")
    work, out = Path(args.work).resolve(), Path(args.out).resolve()
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    src = build_tree(version, work)
    tree = work / "tree"
    stage(src, tree)
    # deb and rpm
    nfpm_tar = tool_download(NFPM, arch, f"https://github.com/goreleaser/nfpm/releases/download/v{NFPM_VERSION}", work)
    with tarfile.open(nfpm_tar) as tar:
        tar.extract("nfpm", work, filter="data")
    config = work / "nfpm.yaml"
    config.write_text(nfpm_config(version, arch, tree), encoding="utf-8")
    run([work / "nfpm", "package", "-f", config, "-p", "deb", "-t", out])
    run([work / "nfpm", "package", "-f", config, "-p", "rpm", "-t", out])
    # AppImage
    tool = tool_download(APPIMAGETOOL, arch, f"https://github.com/AppImage/appimagetool/releases/download/{APPIMAGETOOL_VERSION}", work)
    tool.chmod(0o755)
    appdir = make_appdir(tree, work / "AppDir")
    target = out / f"nim-{version}-{RPM_ARCH[arch]}.AppImage"
    env = dict(os.environ, ARCH=APPIMAGETOOL[arch][2])
    run([tool, "--appimage-extract-and-run", appdir, target], env=env)
    return 0


# ---- checks -----------------------------------------------------------------------------------

def check_one(name, cmd, version):
    env = dict(os.environ, APPIMAGE_EXTRACT_AND_RUN="1")  # no FUSE on a runner
    done = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=600, check=False, env=env)
    first = done.stdout.splitlines()[:1]
    ok = done.returncode == 0 and bool(first) and first[0].startswith(f"Nim Compiler Version {version} ")
    return name, ok, f"exit {done.returncode}\n{done.stdout}\n{done.stderr}".strip()


def cmd_check(args):
    """Run nim from the deb (unpacked with dpkg-deb) and from the AppImage. The rpm is not run: only its lead is checked."""
    version, out, work = args.version, Path(args.out).resolve(), Path(args.work).resolve()
    results = []
    debs = sorted(out.glob("nim_*.deb"))
    results.append(("deb present", len(debs) == 1, str(debs)))
    if len(debs) == 1:
        root = work / "deb-root"
        root.mkdir(parents=True, exist_ok=True)  # dpkg-deb -x does not create it
        run(["dpkg-deb", "-x", debs[0], root])
        results.append(check_one("deb: nim --version", [root / PREFIX.lstrip("/") / "bin" / "nim", "--version"], version))
        link = root / "usr" / "bin" / "nim"
        results.append(("deb: /usr/bin/nim links to the tree", link.is_symlink() and os.readlink(link) == f"{PREFIX}/bin/nim",
                        str(os.readlink(link) if link.is_symlink() else "no link")))
    rpms = sorted(out.glob("nim-*.rpm"))
    results.append(("rpm present", len(rpms) == 1, str(rpms)))
    if len(rpms) == 1:  # the rpm is not run (no rpm tools on the runner): only its lead is checked
        results.append(("rpm: lead of an rpm file", rpms[0].read_bytes()[:4] == b"\xed\xab\xee\xdb", str(rpms[0])))
    images = sorted(out.glob("nim-*.AppImage"))
    results.append(("AppImage present", len(images) == 1, str(images)))
    if len(images) == 1:
        results.append(check_one("AppImage: nim --version", [images[0], "--version"], version))
    for name, ok, detail in results:
        print(f"[{'ok' if ok else 'FAIL'}] {name}" + ("" if ok else f"\n{detail}"))
    if args.junit:
        suite = ET.Element("testsuite", name="packages", tests=str(len(results)), failures=str(sum(1 for _, ok, _ in results if not ok)))
        for name, ok, detail in results:
            case = ET.SubElement(suite, "testcase", classname="packages", name=name)
            if not ok:
                ET.SubElement(case, "failure", message=f"{name} failed").text = detail
        ET.ElementTree(suite).write(args.junit, encoding="utf-8", xml_declaration=True)
    return 0 if all(ok for _, ok, _ in results) else 1


def cmd_sums(args):
    """Write SHA256SUMS for the files of a folder (names only, sorted)."""
    folder = Path(args.out)
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.name != "SHA256SUMS")
    (folder / "SHA256SUMS").write_text("".join(f"{sha256_of(p)}  {p.name}\n" for p in files), encoding="utf-8")
    return 0


def cmd_bundle(args):
    """Put the attestation bundle next to the files as <release tag>.intoto.jsonl (where Scorecard looks for it)."""
    if not VERSION_RE.match(args.version) or not Path(args.bundle).is_file():
        raise SystemExit(f"bad version or no bundle: {args.version} {args.bundle}")
    shutil.copy2(args.bundle, Path(args.dir) / f"{release_tag(args.version)}.intoto.jsonl")
    return 0


def release_files(folder):
    return sorted(p for p in Path(folder).iterdir() if p.is_file())


def cmd_publish(args):
    """Verify the attestation of every file with `gh attestation verify`, then make the release nim-<version>."""
    if not VERSION_RE.match(args.version):
        raise SystemExit(f"not a version: {args.version}")
    repo = need("GITHUB_REPOSITORY")
    files = release_files(args.dir)
    if not files:
        raise SystemExit(f"no files in {args.dir}")
    for f in files:
        if f.suffix != ".jsonl":  # the bundles are not attested themselves
            run(["gh", "attestation", "verify", f, "--repo", repo])
    tag = release_tag(args.version)
    notes = (f"Nim {args.version}: the compiler and nimble as deb, rpm and AppImage (amd64, arm64), built from the source archive "
             f"whose SHA-256 is the one nim-lang.org publishes. Verify a file: `gh attestation verify FILE --repo {repo}`.")
    run(["gh", "release", "create", tag, "--repo", repo, "--target", need("GITHUB_SHA"), "--title", f"Nim {args.version}",
         "--notes", notes, "--", *files])
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="step", required=True)
    sub.add_parser("plan").set_defaults(func=cmd_plan)
    pub = sub.add_parser("publish")
    pub.set_defaults(func=cmd_publish)
    pub.add_argument("--version", required=True)
    pub.add_argument("--dir", type=Path, required=True)
    bun = sub.add_parser("bundle")
    bun.set_defaults(func=cmd_bundle)
    bun.add_argument("--bundle", type=Path, required=True)
    bun.add_argument("--dir", type=Path, required=True)
    bun.add_argument("--version", required=True)
    for name, func in (("build", cmd_build), ("check", cmd_check), ("sums", cmd_sums)):
        p = sub.add_parser(name)
        p.set_defaults(func=func)
        p.add_argument("--out", type=Path, required=True)
        if name != "sums":
            p.add_argument("--version", required=True)
            p.add_argument("--work", type=Path, required=True)
        if name == "build":
            p.add_argument("--arch", choices=ARCHES, required=True)
        if name == "check":
            p.add_argument("--junit", type=Path)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
