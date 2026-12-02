# Debian release contract, version 1

## Upstream repository marker

Commit `embarcos-pkg.json` at the root of the upstream default
branch. EmbarcOS reads this [marker](../schema/embarcos-pkg.schema.json)
to recognize an admitted project and find the release it advertises.

```json
{
  "schema_version": 1,
  "url": "https://github.com/example/window-manager",
  "release_tag": "v1.2.3",
  "name": "Example Window Manager",
  "description": "A lightweight window manager for the X Window System."
}
```

Set `schema_version` to `1` for this marker format. Update `release_tag`
on the upstream default branch when preparing a new
release. Tag a commit that already contains the same `url` and
`release_tag`. The importer checks both copies of the marker and waits for
the advertised release to be published. Upstream CI generates the
release manifest and checksums from the finished binaries. EmbarcOS
checks Debian package names against the reviewed registry policy and
architecture coverage against the release manifest.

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
      "asset": "common-data_1.2.3-1+deb12u1+202612021830_all.deb",
      "suite": "bookworm",
      "package": "common-data",
      "version": "1.2.3-1+deb12u1+202612021830",
      "architecture": "all",
      "size": 123456,
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    {
      "asset": "common-data_1.2.3-1+deb13u1+202612021830_all.deb",
      "suite": "trixie",
      "package": "common-data",
      "version": "1.2.3-1+deb13u1+202612021830",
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
identities returned by the API. Use `<package>_<version>_<architecture>.deb`
for the downloadable asset filename and manifest entry. Upstream releases may
set a separate display label for the asset. Keep filenames unique with ASCII
letters, digits and `._+-` and the `.deb` suffix. The mirror uses the same
conventional filename for new packages when it fits those characters and
the length limit. Provide `SHA256SUMS` for humans. Preserve relevant source
archives, control and changelog inputs, and packaging/build provenance. The
tag must resolve to the exact source commit recorded in the manifest,
using the repository's full 40- or 64-character Git object ID. Attach
optional `-dbgsym` binaries for upstream debugging outside the manifest.
Central collections contain the runtime and companion package set.
An admitted `-src` companion is an `Architecture: all` binary package for
each suite. Use the same suite version as the runtime package and put the
`.dsc` and its referenced archives under `/usr/src/<source-package>/`.
Upstream CI should verify that the installed files can be extracted with
`dpkg-source -x`. List the `-src` `.deb` in `debian-packages.json` and keep
the ordinary Debian source files available as upstream release assets or
inside a published build provenance archive.

A package identity consists of suite, Package, Version and Architecture. Use
distinct suite-specific revisions such as `1.2.3-1+deb12u1+202612021830` and
`1.2.3-1+deb13u1+202612021830`. Append `+yyyyMMddHHmm` in UTC to the Debian
`Version` field. Use the tagged source commit's timestamp so every suite,
architecture and retry uses the same minute. For native packaging, the suite
marker and timestamp can follow the upstream version, as in
`0.4.3+deb12u1+202612021830`. Check upgrades against the actual prior controls
with `dpkg --compare-versions NEW gt OLD`. A tilde sorts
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
