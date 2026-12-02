# Debian release contract, version 1

## Upstream repository marker

Commit `embarcos-pkg.json` at the root of the upstream default
branch. This is the [versioned marker](../schema/embarcos-pkg.schema.json)
EmbarcOS reads to recognize an admitted repository and find the package
metadata it publishes. Keep it in the source tree used for each release.

```json
{
  "schema": 1,
  "repository": "https://github.com/example/window-manager",
  "manifest": "debian-packages.json",
  "suites": ["bookworm", "trixie"],
  "architectures": ["amd64", "arm64", "armhf"],
  "packages": {
    "example-window-manager": "any",
    "example-window-manager-session": "all"
  }
}
```

`any` declares one build for each of the three architectures per suite.
`all` declares a single architecture-independent binary per suite. The
default-branch marker's package names must match the reviewed registry
policy. For a manifest-bearing release, the importer reads the marker at
the exact commit resolved from its tag and verifies that the release
contains precisely the declared packages with the declared architecture
classes. The marker contains stable project metadata. The release
manifest records each build's version, exact filename, size and checksum.

## Published release manifest

Publish a stable GitHub release in the admitted repository. Attach the
runtime `.deb` packages and `debian-packages.json`. A release must represent
one coherent version of the source across Bookworm and Trixie. For every
runtime or companion package record the three Debian architectures or one
`Architecture: all` asset per suite. Use the same Debian version across
machine architectures within a suite. Build and install-test each declared
target with its official Debian dependencies. A suite is a declared build
target and must be recorded independently of the Debian control fields.

The [JSON Schema](../schema/debian-packages.schema.json) defines the on-wire
format. The example is a complete manifest for a project with one
architecture-independent package. The sample SHA-256 values, sizes and
source commit are illustrative.

```json
{
  "schema": 1,
  "repository": "https://github.com/example/common-data",
  "tag": "v1.2.3",
  "source_commit": "1111111111111111111111111111111111111111",
  "packages": [
    {
      "asset": "common-data_1.2.3-1.deb12u1_all.deb",
      "suite": "bookworm",
      "package": "common-data",
      "version": "1.2.3-1.deb12u1",
      "architecture": "all",
      "size": 123456,
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    {
      "asset": "common-data_1.2.3-1.deb13u1_all.deb",
      "suite": "trixie",
      "package": "common-data",
      "version": "1.2.3-1.deb13u1",
      "architecture": "all",
      "size": 123789,
      "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    }
  ]
}
```

Generate `Package`, `Version` and `Architecture` from the completed Debian
binaries with `dpkg-deb`. Compute the exact byte sizes and SHA-256 hashes.
Use the actual asset names returned by GitHub. GitHub may normalize parts of
filenames. Stage intended filenames and validate all artifacts before
creating the release, then validate the manifest against the names and
identities returned by the API. Assets are resolved inside the upstream
release. Keep names unique with ASCII letters, digits and `._+-` and the
`.deb` suffix. Provide `SHA256SUMS` for humans. Preserve relevant source
archives, control and changelog inputs, and packaging/build provenance. The
tag must resolve to the exact source commit recorded in the manifest,
using the repository's full 40- or 64-character Git object ID. Attach
optional `-dbgsym` binaries for upstream debugging outside the manifest.
Central collections contain the runtime and companion package set.

A package identity consists of suite, Package, Version and Architecture. Use
distinct suite-specific revisions, for example `1.2.3-1.deb12u1` and
`1.2.3-1.deb13u1`. For native packaging, a suite marker can follow the
upstream version, as in `0.4.2+deb12u1`. Check upgrades against the actual
prior controls with `dpkg --compare-versions NEW gt OLD`. A tilde sorts
before the corresponding unsuffixed version. If a build's bytes differ,
advance its revision. When multiple versions are present, the mirror
selects by Debian ordering and requires a complete, coherent source release.

Create a draft from the release tag, upload binaries and supporting assets,
then upload and verify the manifest and checksums. Publish after every
required build, test and asset check succeeds. A retry reuses verified
identical assets. An incomplete draft can receive missing assets. A
published content conflict or missing file is an error. Prepare a new
version to correct previously published package bytes. Keep debug and source
artifacts available in the upstream release.
