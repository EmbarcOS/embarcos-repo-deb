# Use the EmbarcOS repository on Debian

The EmbarcOS APT repository provides supplemental packages for Debian 12
(Bookworm) and Debian 13 (Trixie) on `amd64`, `arm64`, and `armhf`.
Keep your official Debian sources enabled to resolve dependencies.

| Debian release | EmbarcOS package collection |
| --- | --- |
| Debian 12 (`bookworm`) | [Bookworm release](https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/bookworm) |
| Debian 13 (`trixie`) | [Trixie release](https://github.com/EmbarcOS/embarcos-repo-deb/releases/tag/trixie) |

## Register the repository

Install the tools used to download and check the signing key. If you are
running these commands as root, omit `sudo`.

```sh
sudo apt-get update
sudo apt-get install ca-certificates curl gnupg
```

Copy the following into a shell. It selects the repository from the Debian
suite and architecture, verifies the signing key against the EmbarcOS primary
fingerprint, and writes `/etc/apt/sources.list.d/embarcos.sources`.

```sh
(
  set -eu
  . /etc/os-release
  suite=${VERSION_CODENAME:-unknown}
  case "$suite" in
    bookworm|trixie) ;;
    *) printf 'Unsupported Debian suite: %s\n' "$suite" >&2; exit 1 ;;
  esac

  arch=$(dpkg --print-architecture)
  case "$arch" in
    amd64|arm64|armhf) ;;
    *) printf 'Unsupported Debian architecture: %s\n' "$arch" >&2; exit 1 ;;
  esac

  base="https://github.com/EmbarcOS/embarcos-repo-deb/releases/download/$suite"
  expected='90D0B6A4AAF028C7CD121BF2757FB2F3D4B76BA5'
  key=$(mktemp)
  trap 'rm -f "$key"' EXIT
  curl --fail --silent --show-error --location \
    --output "$key" "$base/embarcos-archive-key.asc"
  details=$(gpg --no-options --batch --with-colons --show-keys "$key")
  actual=$(printf '%s\n' "$details" | awk -F: '
    $1 == "pub" { count++; primary = 1; next }
    $1 == "fpr" && primary { fingerprint = $10; primary = 0 }
    END { if (count == 1) print fingerprint }
  ')
  if [ "$actual" != "$expected" ]; then
    printf 'EmbarcOS signing key fingerprint check failed.\n' >&2
    exit 1
  fi

  sudo install -d -m 0755 /etc/apt/keyrings
  sudo install -m 0644 "$key" /etc/apt/keyrings/embarcos-archive-key.asc
  sudo tee /etc/apt/sources.list.d/embarcos.sources >/dev/null <<EOF
Types: deb
URIs: $base/
Suites: ./
Architectures: $arch
Signed-By: /etc/apt/keyrings/embarcos-archive-key.asc
EOF
)
```

`Suites: ./` tells APT to find the flat package index directly under the
release URL. `Signed-By` limits that source entry to the verified EmbarcOS
key. [Debian sources.list manual](https://manpages.debian.org/bookworm/apt/sources.list.5.en.html)

## Update and install packages

With `apt`, refresh the package lists and install a package.

```sh
sudo apt update
sudo apt install onboard-cpp
```

The equivalent `apt-get` commands make the update fail if any configured
repository cannot be refreshed. [Debian apt-get manual](https://manpages.debian.org/trixie/apt/apt-get.8.en.html)

```sh
sudo apt-get update --error-on=any
sudo apt-get install onboard-cpp
```

Run `apt-cache policy <package>` to check the candidate version and its
repository. Use these package names with `apt install` or `apt-get install`.

| Upstream project | Runtime packages | Debian source companion |
| --- | --- | --- |
| Openbox Budgie | `openbox-budgie`, `openbox-budgie-session` | `openbox-budgie-src` |
| Onboard C++ | `onboard-cpp` | `onboard-cpp-src` |
| Twofing | `twofing` | `twofing-src` |
| evdev right-click emulation | `evdev-rce` | `evdev-rce-src` |
| kplex | `kplex` | `kplex-src` |
| modbus-wind | `sen0658-pc` | `sen0658-pc-src` |
| dist2land | `dist2land` | `dist2land-src` |
| xtide-nearest | `xtide-nearest` | `xtide-nearest-src` |
| stdcdec | `stdcdec` | `stdcdec-src` |
