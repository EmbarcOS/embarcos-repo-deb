# Prepare an upstream project for the EmbarcOS Debian repository

Replace the bracketed values and give the prompt below to a coding assistant
with access to the upstream repository. Use the project’s actual Debian package
names, including any companion packages you want EmbarcOS to distribute.

The authoritative requirements are in the [Debian release contract](contract.md),
[marker schema](../schema/embarcos-pkg.schema.json), and
[manifest schema](../schema/debian-packages.schema.json).

## Copy-ready prompt

```text
Prepare [https://github.com/owner/repository] to publish Debian packages for the
EmbarcOS Debian repository. The project is [display name] and [short description].
The binaries to distribute are [Debian package names]. Use [release tag] or
propose the next appropriate release tag based on the upstream versioning policy.

Read the upstream repository instructions, packaging, test suite, and release
workflow on its current default branch. Read `docs/contract.md` and the JSON
schemas at https://github.com/EmbarcOS/embarcos-repo-deb. Reuse the project's
existing packaging and CI where practical. Keep all compilation, package tests,
and release publication in the upstream repository. The EmbarcOS registry reads
the marker and validates and copies published binaries byte for byte. The marker
and the release conventions are the upstream integration points.

### Build and test

1. Build and install-test the packages in official Debian Bookworm and Trixie
   environments using each suite's dependencies. Cover amd64, arm64, and armhf
   for each suite. For a genuinely architecture-independent package, publish
   one binary with `Architecture: all` per suite and test its installation.
   Run the project's relevant tests and verify that each package installs in a
   clean environment for its declared target.
2. Derive one UTC build minute from the tagged source commit's Git committer
   timestamp. Use this same value across both suites, every architecture, and
   workflow retries. Add a suite-specific revision and `+yyyyMMddHHmm` to the
   actual Debian `Version` field, as in `1.2.3-1+deb12u1+202612021830` for
   Bookworm and `1.2.3-1+deb13u1+202612021830` for Trixie. Keep versions equal
   across architectures within each package and suite. Validate upgrades with
   `dpkg --compare-versions "$new_version" gt "$previous_version"` against the
   actual prior package versions. Advance the package revision if published
   bytes would change.
3. Use standard downloadable filenames such as
   `example_1.2.3-1+deb12u1+202612021830_arm64.deb`. Follow the contract's safe
   filename rules and keep the complete control version in the manifest. GitHub
   asset display labels such as `debian-release:` are optional and separate
   from the filename used for the download.
4. If distributing a `-src` companion, make it an `Architecture: all` binary
   `.deb` for each suite at the corresponding runtime package's Debian version.
   Install the `.dsc` and all referenced archives under
   `/usr/src/<source-package>/`. Install-test it and extract the installed
   source with `dpkg-source -x`. Keep those same Debian source files in the
   upstream release as individual assets or in a build provenance archive.
   Include the `-src` `.deb` in the package manifest.

### Prepare and publish the upstream release

5. Include `embarcos-pkg.json` at the repository root in the upstream PR so
   it lands on the default branch before the tag is published. Use exactly
   `schema_version` (the integer `1`), `url` (the lowercase canonical public
   GitHub repository URL), `release_tag`, `name`, and `description`. The commit
   that receives the release tag must already contain the matching URL and
   tag. Record the full 40- or 64-character Git object ID of the exact commit
   that the tag resolves to.
6. Generate `debian-packages.json` from the tested release bytes. The top-level
   keys are `schema` (the integer `1`), `repository`, `tag`, `source_commit`,
   and `packages`. Every package record has `asset`, `suite`, `package`,
   `version`, `architecture`, `size`, and `sha256`. Get `package`, `version`,
   and `architecture` from `dpkg-deb`, set `suite` from the actual build target,
   and compute the byte size and SHA-256 from the finished `.deb`. Use the
   actual GitHub asset name in `asset`. Include every distributed binary,
   including an admitted `-src` companion. Publish optional debug symbols as
   supporting assets outside the manifest. Generate `SHA256SUMS` and preserve
   relevant Debian source files and build provenance.
7. Open a tested upstream PR. Once the reviewed commit is authorized for
   release, tag that exact commit and publish through upstream CI. Stage and
   verify the complete package matrix before creating a draft release. Recheck
   uploaded assets against GitHub's actual names, sizes, and digests. Attach
   the manifest and checksums, then publish a stable release only after all
   builds, tests, and asset checks pass. On retry, verify and reuse identical
   assets, fill missing assets in a draft, and use a new version to correct
   conflicting published bytes. Verify the published downloads and checksums.

### Request registry admission

8. After the upstream release is published and verified, prepare a reviewed
   PR to https://github.com/EmbarcOS/embarcos-repo-deb for first-time admission.
   Add the canonical public GitHub URL to `repositories.txt` and its immutable
   numeric GitHub repository ID and exact Debian package names to `policy.json`.
   Read the ID from `https://api.github.com/repos/OWNER/REPO`. Run the registry
   validation and read-only sync checks described in its README. Link the
   upstream PR, stable release, and CI results in the registry PR. An admitted
   upstream can advertise later releases by updating its marker and publishing
   the matching tag. Use policy review when changing the admitted package names.
9. Report the upstream PR, release and CI links, the verified target matrix,
   the Debian versions and source companion if present, and the registry PR or
   any specific authorization still needed to publish or open it.
```
