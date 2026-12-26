# nim-pkg

Nim toolchain builds: an Alpine image, a mirror of the upstream images, and deb, rpm and AppImage packages of the compiler.

## Alpine image

[Nim](https://nim-lang.org) on Alpine (musl), built from the source archive of a release, published as `ghcr.io/zystem/nim:<version>-alpine`.

The official `nimlang/nim` images are Debian only since August 2026 and the last official Alpine one is 2.2.6 (its tag `2.2.4-alpine` holds 2.2.6, which has a regression in `std/httpclient` for HTTPS
through an HTTP proxy, [nim-lang/Nim#25319](https://github.com/nim-lang/Nim/issues/25319), fixed in 2.2.8). Static binaries need musl, hence this recipe. When an official Alpine image of a version exists, use it:
the workflow opens an issue when it sees one.

```
docker pull ghcr.io/zystem/nim:2.2.12-alpine
docker run --rm -v "$PWD":/app ghcr.io/zystem/nim:2.2.12-alpine nim c -r --passL:-static hello.nim
```

- The archive of the release is checked against the digest that nim-lang.org publishes (`nim-<version>.tar.xz.sha256`), then `build.sh`, `koch boot -d:release` and `koch tools` build the compiler and `nimble`.
- Contents: Alpine 3.22, `gcc`, `g++`, `musl-dev`, `git`, OpenSSL (with headers), SQLite, PCRE2; `nim`, `nimble`, `nimgrep`, `nimpretty`, `nimsuggest` in `/usr/local/bin`; `/app` is the working directory. `linux/amd64` only.
- `versions.txt` lists the versions to keep; the version that nim-lang.org calls stable is built without being listed. A push that changes the `Dockerfile` or `versions.txt` rebuilds the listed ones; a daily run builds what is
  not published yet. `workflow_dispatch` builds one version by hand. Every build is smoke-tested after the push: the version, a static program, SSL, `nimble`.
- Actions are pinned by the hash of a commit.

## Packages: deb, rpm, AppImage

For a host that is not a container. Each release `nim-<version>-r<N>` (`N` is the release number of the packaging, `PKG_RELEASE` in `tools/pkg.py`; `nim-2.4.2` and `nim-2.4.4` without a suffix are release 1) holds the Nim compiler and `nimble` built from the source archive (checked against the digest that nim-lang.org publishes), for `amd64` and `arm64`: `nim_<version>-<N>_<arch>.deb`, `nim-<version>-<N>.<arch>.rpm`, `nim-<version>-<arch>.AppImage`, `SHA256SUMS` and `nim-<version>-r<N>.intoto.jsonl` (build provenance, SLSA Build L2). `packages.txt` lists the versions to keep (2.4.2 is the one that nim-analyzer embeds); the stable version is built without being listed. `tools/pkg.py` does the work (tests: `python3 -m pytest tests`), `.github/workflows/packages.yml` runs it.

- The packages install the tree in `/opt/nim` and link `nim`, `nimble`, `nimgrep`, `nimpretty`, `nimsuggest` in `/usr/bin`. They need a C compiler (`gcc`); `git`, `ca-certificates` and the old PCRE library (`libpcre3` in deb, `pcre` in rpm) are recommended: `nimgrep` and `std/re` load it at run time and fail without it (release 1 does not recommend it). They are built on Ubuntu 24.04 (glibc 2.39): older systems may not run them.
- The AppImage starts `nim`; call it through a link named `nimble` (and so on) to start that tool.
- Verify a file: `gh attestation verify FILE --repo zystem/nim-pkg`.

Status (2026-12-26): release 1 of 2.4.2 and 2.4.4 was built and published by the workflow. The deb of 2.4.2 (amd64) was checked on 2026-12-26: its checksum and attestation, `apt install` in a clean `ubuntu:24.04` container, `nim`, `nimble`, a compiled program, and `apt remove`. `nimgrep` did not start there (no libpcre): release 2 recommends it. **Not run**: the rpm on an rpm system, the AppImage by hand, the arm64 files, `nimsuggest`, `nimble install`. The rpm is not run in CI, only its lead is checked.

## Mirror of the upstream Debian images

`mirror.txt` lists `<tag> <digest>` of upstream `nimlang/nim` images. The `mirror` workflow copies each one, registry to registry (`crane copy`), to `ghcr.io/zystem/nim-upstream:<tag>`, reads the digest back and fails when it differs, so the copy is the same manifest, byte for byte, and a pin by digest works against either registry. Lines `watch 2.4.*`, `watch 2.2.*` and `watch 1.6.*` (the older images are for projects that test against their floor version) make the daily run look at the tags of `nimlang/nim`: each new `x.y.z` that matches is copied, its digest is read back, and the workflow opens a pull request that adds its line to `mirror.txt` (a version that was listed is never changed by this; while that pull request is open the next run leaves it alone). That needs the setting "Allow GitHub Actions to create and approve pull requests" of the repository (it is off now). A daily run puts a tag back that was removed or changed; when the upstream tag has moved to another digest, the log says so and the listed one is kept. `tools/mirror.py` does the work (tests: `python3 -m pytest tests`); its results go to a JUnit XML file kept as a build artifact.

```
COPY --from=ghcr.io/zystem/nim-upstream:2.4.0@sha256:<digest of the line in mirror.txt> /opt/nim /opt/nim
```

Status (2026-12-25): the discovery and the pull request are covered by unit tests with a fake `crane`; they have **not run** against the registry or on GitHub.

Run on 2026-12-15 at 23:30 UTC (the first run, after the merge): `2.4.0` was copied and its digest read back equal to the listed one. The package `nim-upstream` can be pulled without a login (checked on 2026-12-16 with an empty Docker config), so it needs no change in the package settings.

Licence: MIT (the recipe; Nim has its own).
