#!/usr/bin/env python3
"""Copy the upstream nimlang/nim images listed in mirror.txt to ghcr.io/<owner>/nim-upstream.

The copy is registry to registry (`crane copy`), so the manifest, and its digest, stay the same.
After each copy the digest of the destination tag is read back and compared with the listed one.
Writes a JUnit XML file (one test case per listed tag); the exit code is 1 when any entry failed.
"""
import argparse
import fnmatch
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


VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
WATCH_RE = re.compile(r"^[0-9A-Za-z.*?-]{1,64}$")


def parse_file(text):
    """Return ([(tag, digest)], [glob]) from the text of mirror.txt; raise ValueError with the line number.

    A line "watch <glob>" (for example "watch 2.4.*") names the upstream versions x.y.z to add when they appear."""
    out, seen, globs = [], set(), []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if parts[0] == "watch":
            if len(parts) != 2 or not WATCH_RE.match(parts[1]):
                raise ValueError(f"line {number}: want 'watch <glob>', got {raw!r}")
            globs.append(parts[1])
            continue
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
    return out, globs


def parse_list(text):
    """The listed [(tag, digest)] only (see parse_file)."""
    return parse_file(text)[0]


def new_tags(upstream_tags, globs, listed):
    """Upstream tags x.y.z that match a watch glob and are not listed yet, newest last."""
    have = {tag for tag, _ in listed}
    found = {t for t in upstream_tags if VERSION_RE.match(t) and t not in have and any(fnmatch.fnmatchcase(t, g) for g in globs)}
    return sorted(found, key=lambda t: tuple(int(x) for x in t.split(".")))


def discover(crane, globs, listed):
    """Look at the upstream tags once; return [(tag, digest)] of the new ones. A tag whose digest cannot be read is skipped."""
    if not globs:
        return []
    code, out, err = run_crane(crane, ["ls", "--", SOURCE])
    if code != 0:
        raise RuntimeError(f"cannot list the tags of {SOURCE}: {err}")
    found = []
    for tag in new_tags(out.split(), globs, listed):
        code, digest, err = run_crane(crane, ["digest", "--", f"{SOURCE}:{tag}"])
        if code != 0 or not DIGEST_RE.match(digest):
            print(f"[skip] {tag}: digest cannot be read: {err}", file=sys.stderr)
            continue
        found.append((tag, digest))
    return found


def add_lines(text, added):
    """The text of mirror.txt with '<tag> <digest>' lines appended (the file keeps its comments and order)."""
    body = text if text.endswith("\n") or not text else text + "\n"
    return body + "".join(f"{tag} {digest}\n" for tag, digest in added)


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


def run_prog(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, check=False)


def branch_on_remote(branch):
    """True when origin has the branch (a pull request for these versions is still open). Only exit 2 means no; any other failure stops the run."""
    done = run_prog(["git", "ls-remote", "--exit-code", "--heads", "origin", "--", branch])
    if done.returncode in (0, 2):
        return done.returncode == 0
    raise RuntimeError(f"git ls-remote failed with {done.returncode}: {done.stderr.strip()}")


def cmd_pr(argv):
    """tools/mirror.py pr --file mirror.txt --new FILE: put the lines of FILE into mirror.txt on a branch and open a pull request."""
    ap = argparse.ArgumentParser(prog="mirror.py pr")
    ap.add_argument("--file", default="mirror.txt", type=Path)
    ap.add_argument("--new", type=Path, required=True)
    args = ap.parse_args(argv)
    added = parse_list(args.new.read_text(encoding="utf-8"))
    if not added:
        print("nothing new")
        return 0
    text = args.file.read_text(encoding="utf-8")
    have = {t for t, _ in parse_list(text)}
    added = [(t, d) for t, d in added if t not in have]
    if not added:
        print("nothing new")
        return 0
    tags = ", ".join(t for t, _ in added)
    branch = "mirror/" + "-".join(t for t, _ in added)
    if branch_on_remote(branch):
        print(f"already proposed: the branch {branch} exists (a pull request is open); not made again")
        return 0
    args.file.write_text(add_lines(text, added), encoding="utf-8")
    steps = [["git", "switch", "-c", branch], ["git", "add", "--", str(args.file)],
             ["git", "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
              "commit", "-s", "-m", f"mirror.txt: add {tags}"], ["git", "push", "origin", "--", branch],
             ["gh", "pr", "create", "--head", branch, "--title", f"mirror: add {tags}",
              "--body", "The mirror workflow found these upstream versions and copied them to nim-upstream; "
                        "each line is the digest it read from nimlang/nim and read back from the copy.\n\n"
                        + "\n".join(f"- {t} {d}" for t, d in added)]]
    for cmd in steps:
        done = run_prog(cmd)
        print(f"+ {' '.join(cmd[:3])} -> {done.returncode}")
        if done.returncode != 0:
            print(done.stderr, file=sys.stderr)
            return 1
    return 0


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["pr"]:
        return cmd_pr(argv[1:])
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", default="mirror.txt", type=Path, help="the list of '<tag> <digest>' (default mirror.txt)")
    ap.add_argument("--owner", required=True, help="owner of the ghcr.io package (lower-cased)")
    ap.add_argument("--junit", type=Path, help="write the results as JUnit XML to this file")
    ap.add_argument("--propose", type=Path, help="write the versions that were found and copied to this file as '<tag> <digest>' lines (not to mirror.txt)")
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
        entries, globs = parse_file(args.file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        print(f"{args.file}: {err}", file=sys.stderr)
        return 2
    if not entries:
        print(f"{args.file} lists nothing: refusing to report success", file=sys.stderr)
        return 2

    try:
        found = discover(crane, globs, entries)
    except (RuntimeError, subprocess.TimeoutExpired) as err:
        print(f"discover: {err}", file=sys.stderr)
        return 1
    for tag, digest in found:
        print(f"[new] {tag}: upstream {digest}")
    dest_repo = f"ghcr.io/{args.owner.lower()}/{DEST_NAME}"
    results = []
    for tag, digest in [*entries, *found]:
        try:
            status, detail = mirror_one(crane, dest_repo, tag, digest)
        except subprocess.TimeoutExpired:
            status, detail = "fail", f"crane timed out for {tag}"
        note = drift(crane, tag, digest) if status == "ok" else ""
        print(f"[{status}] {tag}: {detail}" + (f"\n       note: {note}" if note else ""))
        results.append((tag, status, detail, note))
    if args.junit:
        write_junit(args.junit, results)
    if args.propose:
        good = {r[0] for r in results if r[1] == "ok"}
        args.propose.write_text("".join(f"{t} {d}\n" for t, d in found if t in good), encoding="utf-8")
    return 1 if any(r[1] == "fail" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
