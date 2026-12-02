# EmbarcOS Debian packages

EmbarcOS distributes selected add-ons for official Debian installations. Each
admitted upstream builds and tests its own packages in official Debian
environments and publishes them in its GitHub Releases. This registry validates
those packages and copies their exact bytes into two persistent GitHub
Releases, one flat APT repository per Debian suite.

| Debian suite | GitHub Release | Package architectures |
| --- | --- | --- |
| Bookworm (12) | [bookworm] | `amd64`, `arm64`, `armhf`, `all` |
| Trixie (13) | [trixie] | `amd64`, `arm64`, `armhf`, `all` |

[bookworm]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/bookworm
[trixie]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/trixie

Collections and the [catalog branch] come online at first successful import.
Choose your suite from `VERSION_CODENAME` in `/etc/os-release` and your
architecture from `dpkg --print-architecture`. Use the active entry in
`catalog.json` to select its destination URL and verify the listed SHA-256.
For a reproducible selection, fetch `catalog.json` at the desired catalog
commit. The recorded URLs are release assets, independent of the current
collection assigned to each target. Keep official Debian sources configured
for dependencies when installing a downloaded package with
`sudo apt install ./package-file.deb`.

[catalog branch]: https://github.com/EmbarcOS/embarcos-repo-deb/tree/catalog

Both releases contain signed APT metadata. Follow the setup guide to verify
the archive key and add the repository with `apt` or `apt-get`. [Debian APT setup](docs/debian-apt-setup.md)

## Admit an upstream project

Use the copy-ready prompt to prepare an upstream repository with an AI
coding assistant. [Upstream packaging prompt](docs/upstream-ai-prompt.md)

1. Commit the `embarcos-pkg.json` marker on the upstream default branch
   with `schema_version` set to `1` and the project URL, release tag, name
   and description. Tag that commit using the [Debian release
   contract](docs/contract.md). Upstream CI builds and tests the packages
   and generates `debian-packages.json` and checksums.
2. Add the lower-case canonical public GitHub URL to `repositories.txt`. Leave
   one URL per line. Blank lines and `#` comments are allowed.
3. Add the immutable numeric GitHub repository ID and the required runtime
   and companion package names to `policy.json`. The ID comes from the API
   resource `https://api.github.com/repos/OWNER/REPO`.
4. Open a registry PR. The read-only check requires a valid marker and
   reports verified target coverage or a pending upstream release.
5. Merge the reviewed PR into the default branch. This admits the source.
   The synchronization workflow runs after merge and every six hours.
   It can also be dispatched manually for all sources or one admitted source.

Each manifest-bearing release covers both suites and all three target
architectures for every distributed package. A package whose control
architecture is `all` provides one artifact per suite and is listed once in
that suite's release and APT index. The policy requires the full matrix for
every source. A target exception would require a reviewed contract and policy
change. The marker identifies the one release EmbarcOS checks for each source.

## Maintainer commands

Install `git`, `python3-jsonschema` and the standard Debian dpkg tools. Install
`gnupg` to run the signed APT tests. Run from the repository root.

| Command | Behavior |
| --- | --- |
| `python3 -m mirror validate-registry` | Validate admission URLs and policy |
| `python3 -m mirror validate-spec ./embarcos-pkg.json` | Validate the tracked upstream marker |
| `python3 -m mirror validate-manifest ./debian-packages.json` | Validate a complete upstream manifest |
| `python3 -m mirror validate-manifest ./debian-packages.json --artifacts ./staged` | Also check exact local release output bytes and Debian control fields |
| `python3 -m mirror sync --dry-run` | Read-only planning, download and binary validation |
| `python3 -m mirror sync --dry-run --require-source-specs` | Run the registry PR's marker and release checks |
| `python3 -m mirror sync --dry-run --project bareboat-necessities/onboard-cpp` | Validate one admitted project |
| `python3 -m mirror sign-apt` | Require signing and publish both suites from the accepted catalog |
| `python3 -m unittest discover -v` | Run mirror, GitHub API and real signed APT fixture tests |

Use the default-branch Synchronize Debian releases workflow for production
writes. It serializes imports and APT refreshes in a single concurrency group.
Its verification job has read access and its publishing job has
`contents: write` with the repository's `GITHUB_TOKEN`. The publisher
revalidates the reviewed checkout, metadata and exact bytes. Public upstreams
require no cross-repository token. PRs use `pull_request`, a read-only token
and no signing secrets. Keep the default branch protected by required
reviewed PRs without a direct-push bypass. Allow the Actions repository token
to create releases, tags and the generated `catalog` branch. Exclude the
catalog branch from rules that would require a reviewed PR for its generated
commits. Disable GitHub native release immutability before creating the
persistent collections. Configure the Actions signing key and fingerprint
to publish the metadata that authenticates both APT repositories.
[APT signing and maintenance](docs/apt.md)

## Catalog, updates and recovery

For later updates, commit the new `release_tag` on upstream `main` and
publish the tagged release. The registry picks it up on its next sync. A
missing default-branch marker, unpublished tag, or release awaiting its
generated manifest keeps that source pending. Other ready projects can
still import.
The importer verifies repository IDs, the release tag and commit, declared
assets, SHA-256 and size, and binary control fields. The advertised release
advances only if it provides a coherent set at least as new as the
accepted versions using `dpkg --compare-versions`.

New packages with conventional Debian filenames use the same name upstream
and in the suite release, such as `onboard-cpp_0.4.3+deb13u1+202612021830_arm64.deb`.
Previously accepted binaries keep their catalog download URLs.

Install `openbox-budgie-src` or `onboard-cpp-src` to get the Debian source
files for your suite. They install under `/usr/src/openbox-budgie/` and
`/usr/src/onboard-cpp/`, respectively. Run `dpkg-source -x` on the installed
`.dsc` in a writable working directory to unpack the source tree.

`catalog.json` on the separate `catalog` branch has schema 1 and records the
registry revision, owners, and package history. Each entry records the
package identity, digest and size, source repository/release/tag/commit/asset
identity, the registry revision and timestamp at import, and each
destination suite tag, release ID, asset ID, filename and URL. `active` denotes
the currently selected entries. Older versions remain available by default.
The Git ref advances once all packages in the intended import have verified
central assets. The branch update uses an exact Git ref lease and retains its
previous commit as parent.

If a run fails, check the Actions summary for skipped, pending, imported or
failed items. Inspect any upstream manifest or missing asset mentioned there.
Correct an incomplete draft upstream before publishing it. A published release
with a broken contract needs maintainer intervention upstream before the next
scan can validate it. Failed validation leaves the accepted catalog usable.
If an upload fails partway, some assets can already be visible in Releases.
Rerun the same workflow to verify and reuse those assets. A conflicting
identity or destination asset requires investigation and a new upstream
package revision if bytes changed. The importer never replaces published
binaries. GitHub's empty, unpublished upload placeholders can be cleaned up
on retry. Fix authentication or permission errors before rerunning.

Removing an entry from `repositories.txt` stops future imports for its
source. Reviewed `withdrawn` package names remove entries from the active
selection and signed index at the next successful synchronization. History
and binaries remain. Physical asset deletion is a separate operator action
that can break catalog pins. Ownership belongs to the numeric source
repository ID. To transfer ownership, review a policy entry in
`ownership_transfers` with the package name and `{"from": OLD_ID, "to": NEW_ID}`,
remove the previous source from admission and provide a version newer than
its accepted versions. Historical catalog entries retain their origin.

GitHub allows up to 1,000 assets per release and requires each asset to be
under 2 GiB. The publisher checks capacity before uploading and reserves
space for APT metadata. When a collection fills, review a
rotation to a new persistent tag and keep existing tag assets and catalog
URLs available. Initial collections use the two suite tags above. See
[GitHub release limits](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases#storage-and-bandwidth-quotas).
