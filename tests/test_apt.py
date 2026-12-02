"""Exercise flat repository generation, recovery, and authenticated Debian APT."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
import gzip
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from mirror.apt import (
    APT_INDEX_ASSETS, AptError, Config, IndexedPackage, JOURNAL, PUBLIC_KEY, FINGERPRINT,
    indexes, publish, publish_indexes, release_file,
)
from mirror.contract import ARCHITECTURES


class DirectoryTarget:
    """A release-like fixture that can simulate delete-then-upload interruption."""

    def __init__(self, path):
        self.path = path
        self.path.mkdir(parents=True)
        self.writes = []
        self.interrupt_on = None

    def read(self, name):
        path = self.path / name
        return path.read_bytes() if path.exists() else None

    def replace(self, name, data):
        if self.read(name) == data:
            return
        path = self.path / name
        path.unlink(missing_ok=True)
        if name == self.interrupt_on:
            raise RuntimeError("simulated interruption after removal")
        path.write_bytes(data)
        self.writes.append(name)


class FixtureHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        # Use an asset-style front door and redirect to the object URL before serving.
        if self.path.startswith("/repo/releases/download/"):
            self.send_response(302)
            self.send_header("Location", self.path.replace("/repo/releases/download/", "/", 1))
            self.end_headers()
            return
        super().do_GET()

    def log_message(self, *_args):
        pass


@contextmanager
def serve(directory):
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(FixtureHandler, directory=directory))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}/repo/releases/download"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=60, **kwargs)


def fixture_deb(directory, name, architecture, version="1.0-1+deb12u1"):
    tree = directory / f"{name}-{architecture}-build"
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN/control").write_text(
        f"Package: {name}\nVersion: {version}\nArchitecture: {architecture}\n"
        "Maintainer: EmbarcOS tests <test@example.org>\n"
        "Description: Minimal APT fixture\n Optional continuation.\n",
        encoding="utf-8",
    )
    payload = tree / f"usr/share/{name}/marker"
    payload.parent.mkdir(parents=True)
    payload.write_text("EmbarcOS APT fixture\n", encoding="utf-8")
    filename = f"{name}_{version}_{architecture}.deb"
    file = directory / filename
    run("dpkg-deb", "--build", str(tree), str(file))
    data = file.read_bytes()
    return IndexedPackage(file, filename, name, version, architecture, len(data), hashlib.sha256(data).hexdigest())


class IsolatedAPT:
    def __init__(self, root, url, armored_key, architecture):
        self.root = root
        self.root.mkdir()
        lists = root / "lists"
        archives = root / "archives"
        status = root / "var/lib/dpkg/status"
        (lists / "partial").mkdir(parents=True)
        (archives / "partial").mkdir(parents=True)
        status.parent.mkdir(parents=True)
        status.touch()
        logs = root / "var/log"
        (logs / "apt").mkdir(parents=True)
        empty = root / "empty.d"
        empty.mkdir()
        key = root / "signer.asc"
        key.write_bytes(armored_key)
        sourceparts = root / "sources.d"
        sourceparts.mkdir()
        (sourceparts / "fixture.sources").write_text(
            f"Types: deb\nURIs: {url}/\nSuites: ./\nArchitectures: {architecture}\nSigned-By: {key}\n",
            encoding="utf-8",
        )
        self.config = root / "apt.conf"
        self.config.write_text(
            f'Dir "{root}";\n'
            'Dir::Etc::sourcelist "/dev/null";\n'
            f'Dir::Etc::sourceparts "{sourceparts}";\n'
            f'Dir::Etc::parts "{empty}";\n'
            'Dir::Etc::main "/dev/null";\n'
            f'Dir::Etc::trustedparts "{empty}";\n'
            f'Dir::Etc::preferencesparts "{empty}";\n'
            'Dir::Etc::trusted "/dev/null";\n'
            f'Dir::State::lists "{lists}";\n'
            f'Dir::State::status "{status}";\n'
            f'Dir::Cache::archives "{archives}";\n'
            f'APT::Architecture "{architecture}";\n'
            f'APT::Architectures {{ "{architecture}"; }};\n'
            'Acquire::http::Proxy "DIRECT";\n'
            'Acquire::Languages "none";\n'
            'Acquire::Retries "0";\n'
            'APT::Sandbox::User "";\n'
            'Debug::NoLocking "true";\n'
            'Dpkg::Use-Pty "false";\n'
            f'DPkg::Options {{ "--root={root}"; "--force-not-root"; "--log={logs / "dpkg.log"}"; }};\n',
            encoding="utf-8",
        )

    def get(self, *args, success=True):
        env = dict(os.environ, APT_CONFIG=str(self.config), LC_ALL="C")
        result = subprocess.run(
            ["/usr/bin/apt-get", *args], env=env, capture_output=True, text=True, timeout=40,
        )
        output = result.stdout + result.stderr
        if success and result.returncode:
            raise AssertionError(f"APT {args} exited with {result.returncode}:\n{output}")
        if not success and not result.returncode:
            raise AssertionError(f"APT {args} accepted an invalid repository:\n{output}")
        return output


class PackageFixture:
    def setUp(self):
        temp = TemporaryDirectory(prefix="embarcos-apt-fixture-")
        self.addCleanup(temp.cleanup)
        self.workdir = Path(temp.name)
        self.arch = run("dpkg", "--print-architecture").stdout.strip()
        os_release = Path("/etc/os-release").read_text(encoding="utf-8")
        self.suite = "bookworm" if "VERSION_CODENAME=bookworm" in os_release else "trixie"
        self.tag = self.suite
        self.target = DirectoryTarget(self.workdir / "web" / self.tag)
        suffix = "deb12u1" if self.suite == "bookworm" else "deb13u1"
        self.binaries = {
            architecture: fixture_deb(self.workdir, "em-apt-native", architecture, f"1.0-1+{suffix}")
            for architecture in ARCHITECTURES
        }
        self.native = self.binaries[self.arch]
        self.common = fixture_deb(self.workdir, "em-apt-common", "all", f"1.0-1+{suffix}")
        self.packages = [*self.binaries.values(), self.common]
        for package in self.packages:
            (self.target.path / package.filename).write_bytes(package.path.read_bytes())

class IndexTest(PackageFixture, unittest.TestCase):
    def test_index_refuses_wrong_architecture_or_metadata(self):
        with self.assertRaisesRegex(AptError, "incompatible architecture"):
            indexes(self.tag, [fixture_deb(self.workdir, "em-apt-other", "i386")])
        original = self.native
        for invalid, message in [
            (replace(original, filename="../x.deb"), "unsafe APT package filename"),
            (replace(original, architecture="all"), "unexpected architecture"),
            (replace(original, sha256="0" * 64), "changed after validation"),
        ]:
            with self.subTest(message=message):
                with self.assertRaisesRegex(AptError, message):
                    indexes(self.tag, [invalid])


    def test_index_records_all_architectures_and_literal_asset_names(self):
        result = indexes(self.tag, self.packages)
        self.assertEqual(gzip.decompress(result["Packages.gz"]), result["Packages"])
        assert_stanza = result["Packages"].decode("utf-8")
        for package in self.packages:
            self.assertIn(f"Filename: {package.filename}\n", assert_stanza)
            self.assertIn(f"SHA256: {package.sha256}\n", assert_stanza)
            self.assertIn(f"Architecture: {package.architecture}\n", assert_stanza)
        self.assertEqual(assert_stanza.count("Architecture: all\n"), 1)
        release = release_file(self.tag, result, datetime.now(timezone.utc))
        self.assertIn(f"Suite: {self.tag}\n".encode(), release)
        self.assertIn(b"Architectures: amd64 arm64 armhf all\n", release)

    def test_publish_indexes_without_signing_creates_only_indexes_and_skips_identical_bytes(self):
        publish_indexes(self.tag, self.packages, self.target)
        self.assertEqual(set(self.target.writes), APT_INDEX_ASSETS)
        self.assertEqual(gzip.decompress(self.target.read("Packages.gz")), self.target.read("Packages"))
        self.target.writes.clear()
        publish_indexes(self.tag, self.packages, self.target)
        self.assertEqual(self.target.writes, [])


class AptTest(PackageFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory(prefix="embarcos-apt-key-")
        cls.addClassCleanup(temp.cleanup)
        home = Path(temp.name)
        args = ("gpg", "--homedir", str(home), "--batch")
        cls.addClassCleanup(run, "gpgconf", "--homedir", str(home), "--kill", "gpg-agent")
        try:
            run(*args, "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-gen-key", "Temporary APT Test <test@example.org>", "ed25519", "sign", "1d")
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"temporary GnuPG test key generation failed: {exc.stderr}") from exc
        listing = run(*args, "--with-colons", "--list-secret-keys").stdout
        fingerprint = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
        secret = run(*args, "--armor", "--export-secret-keys", fingerprint).stdout
        cls.config = Config(secret, fingerprint)

    def publish(self, *, now=None):
        return publish(self.tag, self.packages, self.workdir, self.config, self.target, now=now)

    def test_signed_update_and_install_over_http(self):
        self.assertEqual(self.publish(), self.config.fingerprint)
        self.assertEqual(self.target.read(FINGERPRINT), (self.config.fingerprint + "\n").encode("ascii"))
        self.assertEqual(gzip.decompress(self.target.read("Packages.gz")), self.target.read("Packages"))
        with serve(self.target.path.parent) as url:
            apt = IsolatedAPT(
                self.workdir / "apt", f"{url}/{self.tag}", self.target.read(PUBLIC_KEY), self.arch,
            )
            apt.get("update", "--error-on=any")
            apt.get("install", "--yes", "--no-install-recommends", self.native.package, self.common.package)
            for package in (self.native, self.common):
                self.assertEqual(
                    (apt.root / "usr/share" / package.package / "marker").read_text(encoding="utf-8"),
                    "EmbarcOS APT fixture\n",
                )
            unauth = IsolatedAPT(
                self.workdir / "apt-signature", f"{url}/{self.tag}", self.target.read(PUBLIC_KEY), self.arch,
            )
            signed = self.target.read("InRelease")
            (self.target.path / "InRelease").unlink()
            fallback = IsolatedAPT(
                self.workdir / "apt-detached", f"{url}/{self.tag}", self.target.read(PUBLIC_KEY), self.arch,
            )
            self.assertIn("Release.gpg", fallback.get("update", "--error-on=any"))
            self.target.replace("InRelease", signed.replace(b"Origin: EmbarcOS", b"Origin: Attacker"))
            result = unauth.get("update", "--error-on=any", success=False)
            self.assertRegex(result.lower(), r"signature|openpgp")
            self.target.replace("InRelease", signed)

            bad_package = IsolatedAPT(
                self.workdir / "apt-payload", f"{url}/{self.tag}", self.target.read(PUBLIC_KEY), self.arch,
            )
            bad_package.get("update", "--error-on=any")
            payload = self.target.path / self.native.filename
            original = payload.read_bytes()
            payload.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
            result = bad_package.get("install", "--yes", self.native.package, success=False)
            self.assertIn("Hash Sum mismatch", result)
            payload.write_bytes(original)

            corrupt = IsolatedAPT(
                self.workdir / "apt-hash", f"{url}/{self.tag}", self.target.read(PUBLIC_KEY), self.arch,
            )
            self.target.replace("Packages.gz", b"invalid compressed index")
            self.target.replace("Packages", b"invalid uncompressed index")
            result = corrupt.get("update", "--error-on=any", success=False)
            self.assertRegex(result, r"Hash Sum mismatch|unexpected size")

    def test_signed_index_selects_matching_binary_on_each_architecture(self):
        self.publish()
        with serve(self.target.path.parent) as url:
            for architecture, package in self.binaries.items():
                with self.subTest(architecture=architecture):
                    apt = IsolatedAPT(
                        self.workdir / f"apt-{architecture}", f"{url}/{self.tag}",
                        self.target.read(PUBLIC_KEY), architecture,
                    )
                    apt.get("update", "--error-on=any")
                    apt.get("install", "--download-only", "--yes", package.package, self.common.package)
                    downloads = {
                        item.name: item.read_bytes() for item in (apt.root / "archives").glob("*.deb")
                    }
                    self.assertEqual(downloads, {
                        expected.filename: expected.path.read_bytes() for expected in (package, self.common)
                    })

    def test_resume_changed_index_after_interrupted_replacement(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.publish(now=now)
        old_inrelease = self.target.read("InRelease")
        extra = fixture_deb(self.workdir, "em-apt-extra", self.arch)
        self.packages.append(extra)
        (self.target.path / extra.filename).write_bytes(extra.path.read_bytes())

        self.target.interrupt_on = "Packages.gz"
        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            self.publish(now=now + timedelta(minutes=1))
        intent = self.target.read(JOURNAL)
        self.assertIsNone(self.target.read("Packages.gz"))
        self.assertEqual(self.target.read("InRelease"), old_inrelease)
        self.assertIn(b"Package: em-apt-extra\n", self.target.read("Packages"))

        self.target.interrupt_on = None
        self.target.writes.clear()
        self.publish(now=now + timedelta(minutes=2))
        self.assertEqual(
            self.target.writes, ["Packages.gz", "Release", "Release.gpg", "InRelease"],
        )
        self.assertEqual(self.target.read(JOURNAL), intent)
        self.assertEqual(gzip.decompress(self.target.read("Packages.gz")), self.target.read("Packages"))

    def test_idempotence_and_recovery_with_refresh(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.publish(now=now)
        initial = {name: self.target.read(name) for name in self.target.writes}
        self.assertEqual(self.target.writes[0], JOURNAL)
        self.assertEqual(self.target.writes[-1], "InRelease")
        self.target.writes.clear()
        self.publish(now=now + timedelta(hours=12))
        self.assertEqual(self.target.writes, [])

        self.target.interrupt_on = "InRelease"
        refresh = now + timedelta(hours=25)
        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            self.publish(now=refresh)
        pending = self.target.read(JOURNAL)
        self.assertNotEqual(initial[JOURNAL], pending)
        self.assertIsNone(self.target.read("InRelease"))
        self.assertEqual(initial["Packages"], self.target.read("Packages"))
        self.assertEqual(initial["Packages.gz"], self.target.read("Packages.gz"))
        self.assertNotEqual(initial["Release"], self.target.read("Release"))
        self.assertNotEqual(initial["Release.gpg"], self.target.read("Release.gpg"))

        self.target.interrupt_on = None
        self.target.writes.clear()
        self.publish(now=refresh + timedelta(hours=1))
        self.assertEqual(self.target.writes, ["InRelease"])
        self.assertEqual(self.target.read(JOURNAL), pending)



if __name__ == "__main__":
    unittest.main()
