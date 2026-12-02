# Flat APT repositories

EmbarcOS publishes one flat package index in each suite release. Each index
contains active packages for `amd64`, `arm64`, and `armhf`, plus a single entry
for each package whose architecture is `all`. A configured signer publishes the
authenticated metadata required by APT. The versioned package assets remain
available for direct downloads and catalog pins. APT uses relative package
filenames and downloads the same release assets.

## Client setup

Once a maintainer has activated APT, choose the collection that matches the
`VERSION_CODENAME` in `/etc/os-release`. Use the output of
`dpkg --print-architecture` in your APT source entry.

| Debian suite | Release URI |
| --- | --- |
| bookworm | `https://github.com/EmbarcOS/embarcos-repo-deb/releases/download/bookworm/` |
| trixie | `https://github.com/EmbarcOS/embarcos-repo-deb/releases/download/trixie/` |

Obtain the expected primary fingerprint from the maintainers' trusted
announcement. Each suite publishes `embarcos-archive-key.asc` and
`embarcos-archive-key.fingerprint` for discovery. Compare the downloaded key
with the independently obtained fingerprint before installing it. In this
example the target is Trixie arm64.

```sh
set -eu
expected='REPLACE_WITH_THE_ANNOUNCED_40_HEX_FINGERPRINT'
base='https://github.com/EmbarcOS/embarcos-repo-deb/releases/download/trixie'
key=$(mktemp)
trap 'rm -f "$key"' EXIT
curl --fail --silent --show-error --location "$base/embarcos-archive-key.asc" -o "$key"
actual=$(gpg --batch --with-colons --show-keys "$key" |
  awk -F: '$1=="pub" { primary=1; next } $1=="fpr" && primary { print $10; primary=0 }')
test "$actual" = "$expected"
sudo install -d -m 0755 /etc/apt/keyrings
sudo install -m 0644 "$key" /etc/apt/keyrings/embarcos-archive-key.asc
```

Save this as `/etc/apt/sources.list.d/embarcos.sources`. Set `URIs` to the
selected suite and `Architectures` to your system's architecture. The final slash in
`Suites: ./` tells APT to use the flat path.

```deb822
Types: deb
URIs: https://github.com/EmbarcOS/embarcos-repo-deb/releases/download/trixie/
Suites: ./
Architectures: arm64
Signed-By: /etc/apt/keyrings/embarcos-archive-key.asc
```

Run `sudo apt-get update --error-on=any`. Once the desired package appears,
install it through APT. Keep the official Debian sources enabled to resolve
package dependencies.

## Activation and maintenance

Generate a dedicated OpenPGP archive signing key with a current algorithm
accepted by Debian's APT, such as Ed25519. For example, create a signing key
with GnuPG in a secure environment.

```sh
gpg --quick-generate-key 'EmbarcOS Archive Signing' ed25519 sign 1y
gpg --list-secret-keys --with-fingerprint
```

Configure the protected synchronization job in the repository's GitHub Actions
secrets and variables settings. [Repository settings](https://github.com/EmbarcOS/embarcos-repo-deb/settings/secrets/actions)

| Setting | Value |
| --- | --- |
| `APT_SIGNING_KEY` | Secret containing the contents of the ASCII-armored private key export |
| `APT_SIGNING_FINGERPRINT` | Repository variable with the full 40-hex-character primary fingerprint of that key |
| `APT_SIGNING_PASSPHRASE` | Secret containing the key's passphrase, when applicable |

With an authenticated GitHub CLI, send the private key directly from GnuPG
to GitHub Actions. Replace the example fingerprint with the full primary
fingerprint shown by GnuPG.

```sh
repo=EmbarcOS/embarcos-repo-deb
fingerprint=YOUR_FULL_PRIMARY_FINGERPRINT
gpg --armor --export-secret-keys "$fingerprint" |
  gh secret set APT_SIGNING_KEY --repo "$repo"
gh variable set APT_SIGNING_FINGERPRINT --repo "$repo" --body "$fingerprint"
```

A normal synchronization signs both collections once the
signing key is configured and packages have been imported. To activate or
refresh signing from the accepted catalog, open **Synchronize Debian
releases** in GitHub Actions on `main`, choose **Run workflow**, enable
`sign_existing_only`, and leave `project` empty. This mode requires the
signing configuration and both suite collections. It publishes metadata
from the current catalog without fetching upstream releases. [Synchronize Debian releases](https://github.com/EmbarcOS/embarcos-repo-deb/actions/workflows/sync.yml)

Announce the public fingerprint through a trusted maintainer channel after
verifying the generated metadata. Plan key changes so existing clients
can install the new key and update `Signed-By` in advance of the switch.

With signing inactive, releases that have never been signed still publish
`Packages` and `Packages.gz` for discovery. Standard APT clients require signing
activation before those indexes can be used as a repository. If signing is
withdrawn, existing signed generations are left intact and expire. Packages
remain downloadable from the release collections and catalog. A configured but
unusable signing key causes a reported APT failure.

`Release` describes `Packages` and `Packages.gz` with SHA-256 and SHA-512
hashes. `InRelease` and `Release.gpg` authenticate that metadata.
`Valid-Until` is 72 hours after generation. The scheduled synchronization
refreshes a signed generation after 24 hours even when the binaries remain
unchanged. When upstream validation or binary publication fails, the same
serialized workflow attempts a refresh from the last accepted catalog
without discovering upstream releases again. Monitor APT refresh failures
before the 72-hour deadline and rerun a failed workflow once its cause is resolved.

## Interrupted publication

Each release asset is a separate GitHub object. APT metadata updates can
temporarily return mismatched hashes or missing assets while indexes and
signatures are replaced, or while the CDN serves mixed generations. Catalog
history records the selected binaries independently from those HTTP responses.
During a transient mismatch, retry `apt-get update --error-on=any` after
publication succeeds. Keep signature and hash checks enabled.

The publisher writes `apt-publication.json` first. It holds release intent,
including the selection digest and the exact signatures. On retry it verifies
the stored signatures against the regenerated release metadata and continues
with identical bytes when the selection is still current. If a newer
selection or freshness refresh is due, a new signed intent supersedes the
previous one. `InRelease` is replaced last. All metadata replacements verify
existing bytes and skip identical assets. Packages are never removed as part
of recovery.

A corrupted intent is reported as a publication failure. After confirming
that the catalog and retained package assets are intact, a maintainer may
remove the affected collection's `apt-publication.json` and rerun the signed
synchronization to regenerate it. Additional synchronization attempts can resume
that same generation if an upload was interrupted.

## Testing

Run `python3 -m unittest discover -s tests -p test_apt.py -v` on Debian with
APT, dpkg, and GnuPG installed. The release-like local HTTP fixture uses
temporary signing keys, performs authenticated update and installation,
and checks binary selection for `amd64`, `arm64`, and `armhf` from the same
suite index. It rejects invalid signatures and hashes and exercises
interrupted publication and freshness refresh. GitHub Actions runs this
command in Bookworm and Trixie containers.

See the Debian documentation for
[apt-secure](https://manpages.debian.org/trixie/apt/apt-secure.8.en.html) and
[deb822 APT sources](https://manpages.debian.org/bookworm/apt/sources.list.5.en.html).
