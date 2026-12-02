"""Generate and publish authenticated flat APT metadata for one release collection."""

import base64
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Protocol

from .contract import ARCHITECTURES, SUITES

JOURNAL = "apt-publication.json"
PUBLIC_KEY = "embarcos-archive-key.asc"
FINGERPRINT = "embarcos-archive-key.fingerprint"
APT_INDEX_ASSETS = frozenset({"Packages", "Packages.gz"})
APT_ASSETS = frozenset({
    JOURNAL, PUBLIC_KEY, FINGERPRINT,
    "Release", "Release.gpg", "InRelease",
}) | APT_INDEX_ASSETS
MAX_JOURNAL_BYTES = 128 * 1024
MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_CONTROL_BYTES = 256 * 1024
REFRESH_AFTER = timedelta(hours=24)
VALID_FOR = timedelta(hours=72)
FILENAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,239}\.deb")
DEB_FIELD = re.compile(r"[!-9;-~]+")
INDEX_FIELDS = {"filename", "size", "md5sum", "sha1", "sha256", "sha512"}


class AptError(RuntimeError):
    """APT metadata could not be generated or safely published."""


@dataclass(frozen=True)
class Config:
    signing_key: str = field(repr=False)
    fingerprint: str
    passphrase: str = field(default="", repr=False)

    def __post_init__(self):
        if not re.fullmatch(r"[A-Fa-f0-9]{40}", self.fingerprint):
            raise AptError("APT_SIGNING_FINGERPRINT must be the full primary key fingerprint")
        object.__setattr__(self, "fingerprint", self.fingerprint.upper())
        if not self.signing_key.startswith("-----BEGIN PGP PRIVATE KEY BLOCK-----"):
            raise AptError("APT_SIGNING_KEY must contain an ASCII-armored private key")
        if "\n" in self.passphrase or "\r" in self.passphrase:
            raise AptError("APT_SIGNING_PASSPHRASE must fit on a single line")

    @classmethod
    def from_environment(cls) -> "Config | None":
        key = os.getenv("APT_SIGNING_KEY", "").strip()
        fingerprint = os.getenv("APT_SIGNING_FINGERPRINT", "").strip()
        passphrase = os.getenv("APT_SIGNING_PASSPHRASE", "")
        if not key:
            if passphrase:
                raise AptError("APT_SIGNING_PASSPHRASE was set without APT_SIGNING_KEY")
            return None
        return cls(key, fingerprint, passphrase)


@dataclass(frozen=True)
class IndexedPackage:
    path: Path
    filename: str
    package: str
    version: str
    architecture: str
    size: int
    sha256: str


class MetadataTarget(Protocol):
    def read(self, name: str) -> bytes | None:
        """Read a metadata asset or return None if absent."""

    def replace(self, name: str, data: bytes) -> None:
        """Make the exact bytes available, verifying equality and skipping no-ops."""


def package_stanza(package: IndexedPackage) -> bytes:
    if not FILENAME.fullmatch(package.filename) or ".." in package.filename:
        raise AptError(f"unsafe APT package filename {package.filename!r}")

    with package.path.open("rb") as package_file:
        if (os.fstat(package_file.fileno()).st_size != package.size
                or hashlib.file_digest(package_file, "sha256").hexdigest() != package.sha256):
            raise AptError(f"APT input changed after validation: {package.filename}")

    try:
        control = subprocess.run(
            ["dpkg-deb", "--field", str(package.path.resolve())],
            check=True, capture_output=True, timeout=30,
        ).stdout
        if not 0 < len(control) <= MAX_CONTROL_BYTES:
            raise AptError(f"invalid binary control size in {package.filename}")
        lines = control.decode("utf-8").strip("\n").split("\n")
    except (subprocess.SubprocessError, UnicodeDecodeError) as exc:
        raise AptError(f"unable to read binary control in {package.filename}") from exc

    fields = {}
    key = None
    for line in lines:
        if "\r" in line or "\0" in line:
            raise AptError(f"invalid binary control in {package.filename}")
        if line.startswith((" ", "\t")) and key:
            fields[key].append(line)
            continue
        name, separator, _ = line.partition(":")
        key = name.lower()
        if not separator or not DEB_FIELD.fullmatch(name) or key in fields:
            raise AptError(f"malformed or duplicate binary control field in {package.filename}")
        fields[key] = [line]

    for key, expected in (
        ("package", package.package),
        ("version", package.version),
        ("architecture", package.architecture),
    ):
        lines = fields.get(key, [])
        if len(lines) != 1 or lines[0].partition(":")[2].strip() != expected:
            raise AptError(f"APT input has unexpected {key} in {package.filename}")

    stanza = [
        line for key, lines in fields.items() if key not in INDEX_FIELDS for line in lines
    ]
    stanza.extend((
        f"Filename: {package.filename}",
        f"Size: {package.size}",
        f"SHA256: {package.sha256}",
        "",
        "",
    ))
    return "\n".join(stanza).encode("utf-8")


def indexes(tag: str, packages: Iterable[IndexedPackage]) -> dict[str, bytes]:
    if tag not in SUITES:
        raise AptError(f"unsupported APT release suite {tag!r}")
    architectures = {*ARCHITECTURES, "all"}
    names = set()
    data = bytearray()
    for package in sorted(packages, key=lambda package: package.filename):
        if package.filename in names or package.architecture not in architectures:
            raise AptError(f"duplicate filename or incompatible architecture in {tag}: {package.filename}")
        names.add(package.filename)
        data.extend(package_stanza(package))
        if len(data) > MAX_INDEX_BYTES:
            raise AptError(f"Packages index exceeds its size limit for {tag}")
    plain = bytes(data)
    return {"Packages": plain, "Packages.gz": gzip.compress(plain, mtime=0)}


def release_file(tag: str, index_files: dict[str, bytes], created: datetime) -> bytes:
    lines = [
        "Origin: EmbarcOS",
        "Label: EmbarcOS Supplemental Packages",
        f"Suite: {tag}",
        f"Codename: {tag}",
        f"Architectures: {' '.join((*ARCHITECTURES, 'all'))}",
        f"Date: {format_datetime(created, usegmt=True)}",
        f"Valid-Until: {format_datetime(created + VALID_FOR, usegmt=True)}",
        "Description: Supplemental Debian packages mirrored by EmbarcOS",
        "Acquire-By-Hash: no",
    ]
    for algorithm in ("sha256", "sha512"):
        lines.append(f"{algorithm.upper()}:")
        for name, data in index_files.items():
            lines.append(f" {hashlib.new(algorithm, data).hexdigest()} {len(data)} {name}")
    return ("\n".join(lines) + "\n").encode("ascii")


def publish_indexes(tag: str, packages: Iterable[IndexedPackage], target: MetadataTarget) -> None:
    """Maintain the package indexes for a suite where signing has not been activated."""
    for name, data in indexes(tag, packages).items():
        target.replace(name, data)


class Signer:
    def __init__(self, config: Config, home: Path):
        self.config = config
        self.home = home
        self.run("--import", data=config.signing_key.encode("utf-8"))
        listing = self.run("--with-colons", "--list-secret-keys").decode("ascii", errors="replace")
        fingerprint_pending = False
        fingerprints = []
        for line in listing.splitlines():
            fields = line.split(":")
            if fingerprint_pending and fields[0] == "fpr":
                fingerprints.append(fields[9])
                fingerprint_pending = False
            if fields[0] == "sec":
                fingerprint_pending = True
        if fingerprints != [config.fingerprint]:
            raise AptError("APT signing key does not match the configured primary fingerprint")

    def run(self, *args: str, data: bytes | None = None, signing: bool = False) -> bytes:
        command = [
            "gpg", "--no-options", "--homedir", str(self.home), "--batch",
            "--no-tty", "--yes",
        ]
        if signing:
            command.extend((
                "--pinentry-mode", "loopback", "--passphrase-fd", "0",
                "--local-user", self.config.fingerprint, "--digest-algo", "SHA256",
            ))
            data = (self.config.passphrase + "\n").encode("utf-8")
        try:
            return subprocess.run(
                command + list(args), input=data, check=True, capture_output=True, timeout=30,
            ).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise AptError(f"GnuPG failed during {args[0]}") from exc

    def sign(self, release: bytes, workdir: Path) -> tuple[bytes, bytes]:
        path = workdir / "Release"
        path.write_bytes(release)
        return (
            self.run("--clearsign", "--output", "-", str(path), signing=True),
            self.run("--detach-sign", "--armor", "--output", "-", str(path), signing=True),
        )

    def verify_signature(self, *paths: str) -> None:
        status = self.run("--status-fd", "1", "--verify", *paths).decode("ascii", errors="replace")
        for line in status.splitlines():
            fields = line.split()
            if fields[:2] == ["[GNUPG:]", "VALIDSIG"] and self.config.fingerprint in fields[2:]:
                return
        raise AptError("release signature does not match the configured signing fingerprint")

    def verify(self, release: bytes, inline: bytes, detached: bytes, workdir: Path) -> None:
        path = workdir / "Release"
        signature = workdir / "Release.gpg"
        clearsigned = workdir / "InRelease"
        path.write_bytes(release)
        signature.write_bytes(detached)
        clearsigned.write_bytes(inline)
        self.verify_signature(str(signature), str(path))
        self.verify_signature(str(clearsigned))
        # Cleartext signature serialization may add a final empty line.
        if self.run("--decrypt", str(clearsigned)).rstrip(b"\n") != release.rstrip(b"\n"):
            raise AptError("InRelease does not match the expected Release contents")


def recover(journal: bytes | None, fingerprint: str, selection: str, now: datetime):
    """Recover the exact signed bytes for a recent matching publication."""
    if journal is None:
        return None
    try:
        if len(journal) > MAX_JOURNAL_BYTES:
            raise ValueError("journal size limit exceeded")
        state = json.loads(journal)
        if state["schema"] != 1:
            raise ValueError("unsupported journal format")
        if state["fingerprint"] != fingerprint or state["selection"] != selection:
            return None
        created = datetime.fromtimestamp(state["created"], timezone.utc)
        if not timedelta() <= now - created < REFRESH_AFTER:
            return None
        return (
            created,
            base64.b64decode(state["inrelease"], validate=True),
            base64.b64decode(state["detached"], validate=True),
        )
    except (ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
        raise AptError("unable to read APT publication journal") from exc


def publish(
    tag: str,
    packages: Iterable[IndexedPackage],
    workdir: Path,
    config: Config,
    target: MetadataTarget,
    *,
    now: datetime | None = None,
) -> str:
    """Prepare a generation, persist its recovery intent, then publish metadata."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    index_files = indexes(tag, packages)
    selection = hashlib.sha256(release_file(tag, index_files, datetime.fromtimestamp(0, timezone.utc))).hexdigest()
    journal = target.read(JOURNAL)
    recovered = recover(journal, config.fingerprint, selection, now)

    # A short, private path works even when the checkout path exceeds the gpg-agent
    # socket path limit. Keys never enter the checkout or the release journal.
    with TemporaryDirectory(prefix="embarcos-gpg-") as home, TemporaryDirectory(
        prefix="apt-", dir=workdir,
    ) as prepared:
        try:
            signer = Signer(config, Path(home))
            prepared_path = Path(prepared)
            if recovered:
                created, inline, detached = recovered
                release = release_file(tag, index_files, created)
            else:
                release = release_file(tag, index_files, now)
                inline, detached = signer.sign(release, prepared_path)
            signer.verify(release, inline, detached, prepared_path)
            public_key = signer.run(
                "--export", "--armor", "--export-options", "export-minimal", config.fingerprint,
            )
            if not public_key:
                raise AptError("unable to export the APT public key")
        finally:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["gpgconf", "--homedir", home, "--kill", "gpg-agent"],
                    capture_output=True, timeout=10,
                )

    if not recovered:
        journal = (json.dumps({
            "schema": 1,
            "fingerprint": config.fingerprint,
            "selection": selection,
            "created": int(now.timestamp()),
            "inrelease": base64.b64encode(inline).decode("ascii"),
            "detached": base64.b64encode(detached).decode("ascii"),
        }, sort_keys=True) + "\n").encode("utf-8")
        if len(journal) > MAX_JOURNAL_BYTES:
            raise AptError("APT publication journal exceeds its size limit")
        target.replace(JOURNAL, journal)

    for name, data in index_files.items():
        target.replace(name, data)
    target.replace(PUBLIC_KEY, public_key)
    target.replace(FINGERPRINT, (config.fingerprint + "\n").encode("ascii"))
    target.replace("Release", release)
    target.replace("Release.gpg", detached)
    target.replace("InRelease", inline)
    return config.fingerprint
