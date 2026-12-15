#!/usr/bin/env python3
"""Copy the upstream nimlang/nim images listed in mirror.txt to ghcr.io/<owner>/nim-upstream.

The copy is registry to registry (`crane copy`), so the manifest, and its digest, stay the same.
After each copy the digest of the destination tag is read back and compared with the listed one.
Writes a JUnit XML file (one test case per listed tag); the exit code is 1 when any entry failed.
"""
import argparse
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

SOURCE = "docker.io/nimlang/nim"
DEST_NAME = "nim-upstream"
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
TIMEOUT = 900  # seconds for one crane call


def parse_list(text):
    """Return [(tag, digest)] from the text of mirror.txt; raise ValueError with the line number."""
    out, seen = [], set()
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            raise ValueError(f"line {number}: want '<tag> <digest>', got {raw!r}")
        tag, digest = parts
        if not TAG_RE.match(tag):
            raise ValueError(f"line {number}: not a tag: {tag!r}")
        if not DIGEST_RE.match(digest):
            raise ValueError(f"line {number}: not a full sha256 digest: {digest!r}")
        if tag in seen:
            raise ValueError(f"line {number}: tag {tag!r} is listed twice")
        seen.add(tag)
        out.append((tag, digest))
    return out


def run_crane(crane, args):
    """Run crane with an argument list (never through a shell); return (code, stdout, stderr)."""
    done = subprocess.run([crane, *args], capture_output=True, text=True, timeout=TIMEOUT, check=False)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def mirror_one(crane, dest_repo, tag, digest):
    """Make dest_repo:tag point at digest. Return (status, detail); status is 'ok' or 'fail'."""
    dest = f"{dest_repo}:{tag}"
    code, have, _ = run_crane(crane, ["digest", "--", dest])
    if code == 0 and have == digest:
        return "ok", f"{dest} is already {digest}"
    why = "missing" if code != 0 else f"was {have}"
    code, _, err = run_crane(crane, ["copy", "--", f"{SOURCE}@{digest}", dest])
    if code != 0:
        return "fail", f"copy of {SOURCE}@{digest} to {dest} failed: {err}"
    code, have, err = run_crane(crane, ["digest", "--", dest])
    if code != 0:
        return "fail", f"{dest} cannot be read back after the copy: {err}"
    if have != digest:
        return "fail", f"{dest} is {have} after the copy, expected {digest}"
    return "ok", f"{dest} copied ({why}), digest {digest}"


def drift(crane, tag, digest):
    """Information only: does the upstream tag still point at the listed digest?"""
    code, have, _ = run_crane(crane, ["digest", "--", f"{SOURCE}:{tag}"])
    if code != 0:
        return f"upstream tag {tag} cannot be read now"
    if have != digest:
        return f"upstream tag {tag} now points at {have}; the list keeps {digest}"
    return ""


def write_junit(path, results):
    suite = ET.Element("testsuite", name="mirror", tests=str(len(results)),
                       failures=str(sum(1 for r in results if r[1] == "fail")))
    for tag, status, detail, note in results:
        case = ET.SubElement(suite, "testcase", classname="mirror", name=tag)
        if status == "fail":
            ET.SubElement(case, "failure", message=detail).text = detail
        out = ET.SubElement(case, "system-out")
        out.text = detail + (f"\nnote: {note}" if note else "")
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", default="mirror.txt", type=Path, help="the list of '<tag> <digest>' (default mirror.txt)")
    ap.add_argument("--owner", required=True, help="owner of the ghcr.io package (lower-cased)")
    ap.add_argument("--junit", type=Path, help="write the results as JUnit XML to this file")
    ap.add_argument("--crane", default=None, help="path of crane (default: found in PATH)")
    args = ap.parse_args(argv)

    if not OWNER_RE.match(args.owner):
        print(f"not an owner name: {args.owner!r}", file=sys.stderr)
        return 2
    crane = args.crane or shutil.which("crane")
    if not crane:
        print("crane is not installed (see https://github.com/google/go-containerregistry)", file=sys.stderr)
        return 2
    try:
        entries = parse_list(args.file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        print(f"{args.file}: {err}", file=sys.stderr)
        return 2
    if not entries:
        print(f"{args.file} lists nothing: refusing to report success", file=sys.stderr)
        return 2

    dest_repo = f"ghcr.io/{args.owner.lower()}/{DEST_NAME}"
    results = []
    for tag, digest in entries:
        try:
            status, detail = mirror_one(crane, dest_repo, tag, digest)
        except subprocess.TimeoutExpired:
            status, detail = "fail", f"crane timed out for {tag}"
        note = drift(crane, tag, digest) if status == "ok" else ""
        print(f"[{status}] {tag}: {detail}" + (f"\n       note: {note}" if note else ""))
        results.append((tag, status, detail, note))
    if args.junit:
        write_junit(args.junit, results)
    return 1 if any(r[1] == "fail" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
