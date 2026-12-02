# EmbarcOS Debian packages

EmbarcOS distributes selected add-ons for official Debian installations. Each
admitted upstream builds and tests its own packages in official Debian
environments and publishes them in its GitHub Releases. This registry validates
those packages and copies their exact bytes into persistent release collections
for direct download or optional signed APT access.

| Debian suite | amd64 | arm64 | armhf |
| --- | --- | --- | --- |
| Bookworm (12) | [bookworm-amd64] | [bookworm-arm64] | [bookworm-armhf] |
| Trixie (13) | [trixie-amd64] | [trixie-arm64] | [trixie-armhf] |

[bookworm-amd64]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/bookworm-amd64
[bookworm-arm64]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/bookworm-arm64
[bookworm-armhf]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/bookworm-armhf
[trixie-amd64]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/trixie-amd64
[trixie-arm64]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/trixie-arm64
[trixie-armhf]: https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/trixie-armhf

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

See [optional signed APT setup](docs/apt.md) for authenticated repository access
once a maintainer activates signing.

## Admit an upstream project

1. Commit the `embarcos-pkg.json` marker at the upstream repository
   root on its default branch. Prepare and tag a stable release using the
   [Debian release contract](docs/contract.md). Upstream CI builds and tests
   the packages and attaches `debian-packages.json` to the release.
2. Add the lower-case canonical public GitHub URL to `repositories.txt`. Leave
   one URL per line. Blank lines and `#` comments are allowed.
3. Add the immutable numeric GitHub repository ID and required runtime binary
   package names to `policy.json`. The ID comes from the API resource
   `https://api.github.com/repos/OWNER/REPO`. Include companion packages.
4. Open a registry PR. The read-only check requires a valid marker and
   reports verified target coverage or a pending upstream release.
5. Merge the reviewed PR into the default branch. This admits the source.
   The synchronization workflow runs after merge and every six hours.
   It can also be dispatched manually for all sources or one admitted source.

Each manifest-bearing release covers both suites and all three target
architectures for every distributed package. A package whose control
architecture is `all` provides one artifact per suite and is copied to all
three collections for that suite. The policy requires the full matrix for
every source. A target exception would require a reviewed contract and policy
change. Stable older releases without a manifest are skipped.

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
persistent collections. Configure APT signing only if using the optional
repository.

## Catalog, updates and recovery

The importer checks each tracked marker before scanning stable published
releases through paginated API requests. A missing default-branch marker
keeps that source pending during scheduled synchronization. The importer
verifies repository IDs, release tags and commits, declared assets, SHA-256
and size, and the binary control fields. Release times do not determine version
order. A candidate advances only if it can provide a coherent set at least as
new as the accepted versions using `dpkg --compare-versions`. If candidates
have incomparable package versions, upstream should publish one complete
release that supersedes them. Old uncontracted releases can coexist with a
new compliant release.

`catalog.json` on the separate `catalog` branch has schema 1 and records the
registry revision, owners, and package history. Each entry records the
package identity, digest and size, source repository/release/tag/commit/asset
identity, the registry revision and timestamp at import, and each
destination tag, release ID, asset ID, filename and URL. `active` denotes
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
space for APT metadata when enabled. When a collection fills, review a
rotation to a new persistent tag and keep existing tag assets and catalog
URLs available. Initial collections use the six tags above. See
[GitHub release limits](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases#storage-and-bandwidth-quotas).
