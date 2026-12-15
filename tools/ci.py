#!/usr/bin/env python3
"""Steps of the build workflow: plan, source, smoke, official (see .github/workflows/build.yml).

Each step reads its input from environment variables and writes its outputs to $GITHUB_OUTPUT.
Programs are started with an argument list, never through a shell.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
TIMEOUT = 600
USER_AGENT = "nim-alpine-ci"


def need(name):
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"{name} must be set")
    return value


def fetch(url, headers=None, data=None):
    """GET (or POST when data is given) and return the body as text."""
    # nim-lang.org answers 403 to the default Python-urllib agent
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})}, data=data)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8")


def run(cmd, **kw):
    """Run a program with an argument list; return the CompletedProcess (never raises on a bad exit code)."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, check=False, **kw)


def set_output(name, value):
    with open(need("GITHUB_OUTPUT"), "a", encoding="utf-8") as out:
        out.write(f"{name}={value}\n")


def version_key(version):
    return tuple(int(part) for part in version.split("."))


def listed_versions(text):
    """Versions of versions.txt: lines that are exactly x.y.z (comments and blanks are ignored)."""
    return [line.strip() for line in text.splitlines() if VERSION_RE.match(line.strip())]


def image_name(image):
    return image.lower()


def stable_version():
    stable = "".join(fetch("https://nim-lang.org/channels/stable").split())
    if not VERSION_RE.match(stable):
        raise SystemExit(f"the stable channel says {stable!r}")
    return stable


def published(image, version):
    """True when image:<version>-alpine can be read. Any failure counts as not published: a rebuild is harmless."""
    return run(["crane", "digest", "--", f"{image}:{version}-alpine"]).returncode == 0


def plan(event, requested, image, listed, stable, is_published):
    """Return the versions to build."""
    if requested:
        if not VERSION_RE.match(requested):
            raise SystemExit(f"not a version: {requested}")
        return [requested]
    if event == "push":  # the recipe changed: everything again
        return sorted(set(listed), key=version_key)
    return sorted({v for v in [*listed, stable] if not is_published(image, v)}, key=version_key)


def cmd_plan(_args):
    image = image_name(need("IMAGE"))
    listed = listed_versions(Path("versions.txt").read_text(encoding="utf-8"))
    requested = os.environ.get("INPUT_VERSION", "").strip()
    event = need("EVENT")
    stable = "" if (requested or event == "push") else stable_version()
    todo = plan(event, requested, image, listed, stable, published)
    print(f"to build: {todo}")
    set_output("versions", json.dumps(todo))
    return 0


def cmd_source(_args):
    version = need("VERSION")
    if not VERSION_RE.match(version):
        raise SystemExit(f"not a version: {version}")
    text = fetch(f"https://nim-lang.org/download/nim-{version}.tar.xz.sha256").split()
    if not text or not SHA256_RE.match(text[0]):
        raise SystemExit(f"no digest of nim-{version}.tar.xz")
    set_output("sha", text[0])
    set_output("image", image_name(need("IMAGE")))
    return 0


HELLO = 'echo "static ok"\n'
SSL = ("import std/[httpclient, net]\n"
       "let c = newHttpClient(sslContext = newContext(verifyMode = CVerifyNone))\n"
       "echo c != nil\n")


def smoke_checks(ref, version, work):
    """Yield (name, ok, detail) for each check of the published image; `work` is a directory on the host."""
    Path(work, "h.nim").write_text(HELLO, encoding="utf-8")
    Path(work, "s.nim").write_text(SSL, encoding="utf-8")
    base = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/work",
            "-v", f"{work}:/work", "-w", "/work", ref]

    def check(name, cmd, test):
        done = run(cmd)
        ok = done.returncode == 0 and test(done.stdout)
        return name, ok, f"exit {done.returncode}\n{done.stdout}\n{done.stderr}".strip()

    first = f"Nim Compiler Version {version} [Linux: amd64]"
    yield check("nim version", [*base, "nim", "--version"], lambda o: o.splitlines()[:1] == [first])
    yield check("static program", [*base, "nim", "c", "-r", "--hints:off", "-d:release", "--passL:-static",
                                   "-o:/work/h", "/work/h.nim"], lambda o: "static ok" in o.splitlines())
    yield check("ssl", [*base, "nim", "c", "-r", "--hints:off", "--warnings:off", "-d:ssl", "-o:/work/s", "/work/s.nim"],
                lambda o: "true" in o.splitlines())
    yield check("nimble", [*base, "nimble", "--version"], lambda o: o.startswith("nimble v"))


def write_junit(path, results):
    suite = ET.Element("testsuite", name="smoke", tests=str(len(results)),
                       failures=str(sum(1 for _, ok, _ in results if not ok)))
    for name, ok, detail in results:
        case = ET.SubElement(suite, "testcase", classname="smoke", name=name)
        if not ok:
            ET.SubElement(case, "failure", message=f"{name} failed").text = detail
        ET.SubElement(case, "system-out").text = detail
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def cmd_smoke(args):
    ref, version = need("REF"), need("VERSION")
    with tempfile.TemporaryDirectory() as work:
        results = list(smoke_checks(ref, version, work))
    for name, ok, detail in results:
        print(f"[{'ok' if ok else 'FAIL'}] {name}" + ("" if ok else f"\n{detail}"))
    size = run(["docker", "image", "inspect", "--format", "{{.Size}}", ref]).stdout.strip()
    print(f"size: {size} bytes")
    if args.junit:
        write_junit(args.junit, results)
    return 0 if all(ok for _, ok, _ in results) else 1


def hub_has(version):
    """Is nimlang/nim:<version>-alpine published? An exact tag name, not a substring."""
    query = urllib.parse.urlencode({"page_size": 25, "name": f"{version}-alpine"})
    data = json.loads(fetch(f"https://hub.docker.com/v2/repositories/nimlang/nim/tags?{query}"))
    return any(tag.get("name") == f"{version}-alpine" for tag in data.get("results", []))


def open_titles(repo, token):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    return {item["title"] for item in json.loads(fetch(f"https://api.github.com/repos/{repo}/issues?state=open&per_page=100", headers))}


def create_issue(repo, token, title, body):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "Content-Type": "application/json"}
    fetch(f"https://api.github.com/repos/{repo}/issues", headers, json.dumps({"title": title, "body": body}).encode())


def cmd_official(_args):
    token, repo = need("GH_TOKEN"), need("GITHUB_REPOSITORY")
    if not REPO_RE.match(repo):
        raise SystemExit(f"not a repository: {repo!r}")
    versions = json.loads(os.environ.get("VERSIONS", "[]"))
    existing = None
    for version in versions:
        if not VERSION_RE.match(version) or not hub_has(version):
            continue
        title = f"nimlang/nim:{version}-alpine exists: use it"
        existing = open_titles(repo, token) if existing is None else existing
        if title not in existing:
            create_issue(repo, token, title,
                         f"The official image nimlang/nim:{version}-alpine is published, so this recipe is not needed for {version}.")
            existing.add(title)
            print(f"issue opened: {title}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="step", required=True)
    for name, func in (("plan", cmd_plan), ("source", cmd_source), ("smoke", cmd_smoke), ("official", cmd_official)):
        p = sub.add_parser(name)
        p.set_defaults(func=func)
        if name == "smoke":
            p.add_argument("--junit", type=Path, help="write the results as JUnit XML to this file")
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
