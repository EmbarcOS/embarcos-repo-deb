"""Exercise the mirror with real Debian fixture binaries and a fake release service."""

from copy import deepcopy
from dataclasses import asdict, replace
import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, patch
import subprocess
from tempfile import TemporaryDirectory
import unittest

from mirror import catalog
from mirror import __main__ as cli
from mirror.contract import (
    ARCHITECTURES, MANIFEST, ROOT, SOURCE_SPEC, SUITES, TARGETS, Binary, Invalid, Policy, Source,
    compare_versions, file_digest, inspect_binary, load_policy, validate_manifest, validate_source_spec,
)
from mirror.github import GitHub
from mirror.importer import Release, select, synchronize


DESTINATION = "EmbarcOS/embarcos-repo-deb"
SOURCE = Source("https://github.com/acme/boat", 123, frozenset({"boat", "boat-session"}))
COMMIT = "4" * 40
REVISION = "5" * 64
DEFAULT_HEAD = "c" * 64


def build_package(root, version, suite, arch, package):
    work = root / "tree"
    control = work / "DEBIAN" / "control"
    control.parent.mkdir(parents=True, exist_ok=True)
    control.write_text(
        f"Package: {package}\nVersion: {version}\nArchitecture: {arch}\n"
        f"Maintainer: Tests <test@example.org>\nDescription: Fixture for {suite}\n",
        encoding="utf-8",
    )
    path = root / f"{suite}-{package}-{arch}.deb"
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(work), str(path)],
                   check=True, capture_output=True)
    return Binary(path.name, suite, package, version, arch, path.stat().st_size, file_digest(path))


def manifest(binaries, repo=SOURCE.url, tag="v1", commit=COMMIT):
    return json.dumps({"schema": 1, "repository": repo, "tag": tag, "source_commit": commit,
                       "packages": [asdict(binary) for binary in binaries]}).encode()


def source_spec(source=SOURCE, tag="v1", **fields):
    return json.dumps({"schema_version": 1, "url": source.url, "release_tag": tag, "name": "Boat",
                       "description": "A software package for boats.", **fields}).encode()


class FakeGitHub:
    writable_release = staticmethod(GitHub.writable_release)

    def __init__(self, root):
        self.root = root
        self.repo_ids = {SOURCE.name: SOURCE.id}
        self.listings = {}
        self.commits = {}
        self.specs = {(SOURCE.name, DEFAULT_HEAD): source_spec()}
        self.files = {}
        self.sequence = 10
        self.collections = {}
        self.downloads = []
        self.uploads = 0
        self.fail = False

    def repository(self, repo):
        return {"id": self.repo_ids[repo], "full_name": repo, "default_branch": "main"}

    def default_head(self, repo, branch):
        return DEFAULT_HEAD

    def root_file(self, repo, commit, name, *, max_bytes):
        if name != SOURCE_SPEC:
            raise AssertionError(f"Unexpected GitHub file {name}")
        return self.specs.get((repo, commit))

    def releases(self, repo):
        return [entry[0] for entry in self.listings.get(repo, {}).values()]

    def assets(self, repo, release):
        for row, assets in self.listings.get(repo, {}).values():
            if row["id"] == release:
                return dict(assets)
        for row, assets in self.collections.values():
            if row["id"] == release:
                return dict(assets)
        raise AssertionError(f"Unknown release {repo}/{release}")

    def tag_commit(self, repo, tag):
        return self.commits[repo, tag]

    def asset(self, repo, tag, name, data, add_digest=True):
        self.sequence += 1
        self.files[self.sequence] = data
        from hashlib import sha256
        return {"name": name, "id": self.sequence, "state": "uploaded", "size": len(data),
                "digest": f"sha256:{sha256(data).hexdigest()}" if add_digest else None,
                "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/{name}"}

    def add_release(self, binaries, tag="v1", *, source=SOURCE, state=None, manifest_bytes=None, commit=None):
        repo = source.name
        self.repo_ids[repo] = source.id
        self.sequence += 1
        commit = commit or f"{self.sequence:040x}"
        self.commits[repo, tag] = commit
        self.specs[repo, commit] = self.specs[repo, DEFAULT_HEAD] = source_spec(source, tag)
        row = {"id": self.sequence, "tag_name": tag, "draft": False, "prerelease": False,
               "published_at": "2020-02-03T00:00:00Z"}
        row.update(state or {})
        assets = {binary.asset: self.asset(repo, tag, binary.asset, (self.root / binary.asset).read_bytes())
                  for binary in binaries}
        if manifest_bytes != b"":
            data = manifest(binaries, source.url, tag, commit) if manifest_bytes is None else manifest_bytes
            assets[MANIFEST] = self.asset(repo, tag, MANIFEST, data)
        self.listings.setdefault(repo, {})[tag] = row, assets
        return row, assets

    def download(self, repo, asset, path, *, max_bytes, sha256=None):
        self.downloads.append((repo, asset["name"]))
        data = self.files[asset["id"]]
        if len(data) > max_bytes or len(data) != asset["size"]:
            raise Invalid("Download size mismatch")
        path.write_bytes(data)
        if sha256 and file_digest(path) != sha256:
            raise Invalid("Download checksum mismatch")
        return file_digest(path)

    def find_release(self, repo, tag):
        releases = self.collections if repo == DESTINATION else self.listings.get(repo, {})
        return releases[tag][0] if tag in releases else None

    def ensure_release(self, repo, tag, branch):
        if tag not in self.collections:
            self.sequence += 1
            self.collections[tag] = ({"id": self.sequence, "tag_name": tag, "draft": False,
                                      "prerelease": False, "published_at": "2026-01-01T00:00:00Z"}, {})
        return self.collections[tag][0]

    def ensure_asset(self, repo, release, path, *, name, sha256):
        for tag, (row, assets) in self.collections.items():
            if row["id"] == release:
                if name not in assets:
                    self.uploads += 1
                    assets[name] = self.asset(repo, tag, name, path.read_bytes(), add_digest=self.uploads % 2 == 0)
                    if self.fail:
                        raise Invalid("Upload committed before failure")
                return assets[name]
        raise AssertionError("No destination release")

    def replace_asset(self, repo, release, path, *, name):
        for tag, (row, assets) in self.collections.items():
            if row["id"] == release:
                data = path.read_bytes()
                if name not in assets or self.files[assets[name]["id"]] != data:
                    assets[name] = self.asset(repo, tag, name, data)
                return assets[name]
        raise AssertionError("No destination release")


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.api = FakeGitHub(self.root)
        self.packages = tuple(
            build_package(self.root, version, suite, architecture, package)
            for suite, version in zip(SUITES, ("1.10-1+deb12u1", "1.10-1+deb13u1"))
            for package, architectures in (("boat", ARCHITECTURES), ("boat-session", ("all",)))
            for architecture in architectures
        )
        self.policy = Policy({SOURCE.url: SOURCE}, {}, frozenset(), 1024**2)
        self.empty = {"schema": 1, "entries": [], "owners": {}, "registry_revision": None}
        self.events = []

    def sync(self, state=None, **kwargs):
        return synchronize(self.api, self.policy, state or self.empty, self.root, DESTINATION,
                           "main", REVISION, report=self.events.append, **kwargs)

    def test_registry_validation_and_policy_ids(self):
        policy = load_policy(ROOT / "repositories.txt", ROOT / "policy.json")
        self.assertEqual({source.name: source.id for source in policy.sources.values()}, {
            "bareboat-necessities/openbox-budgie": 1478584703,
            "bareboat-necessities/onboard-cpp": 1475070780,
            "bareboat-necessities/twofing": 401524335,
            "bareboat-necessities/evdev-right-click-emulation": 303191244,
            "bareboat-necessities/kplex": 309329478,
            "bareboat-necessities/modbus-wind": 1256711878,
            "bareboat-necessities/dist2land": 1139887281,
            "bareboat-necessities/lightning-detect": 1482422592,
            "bareboat-necessities/i2c-scan": 1482435495,
            "bareboat-necessities/xtide-nearest": 1140198004,
            "bareboat-necessities/pc-navtex": 373339051,
            "bareboat-necessities/stdcdec": 1482504670,
            "bareboat-necessities/noaa-apt": 321409029,
            "bareboat-necessities/desk-topper": 1487606069,
        })
        scratch = self.root / "repositories.txt"
        for text in ("https://evil.example/acme/boat\n", "https://github.com/acme/boat?x=y\n",
                     f"{SOURCE.url}\n{SOURCE.url}\n", "https://github.com/acme/boat/\n"):
            scratch.write_text(text)
            with self.subTest(text=text), self.assertRaises(Invalid):
                load_policy(scratch, ROOT / "policy.json")

    def test_full_matrix_all_routing_and_untrusted_fields(self):
        _, results = validate_manifest(manifest(self.packages), source=SOURCE)
        self.assertEqual({target for binary in results for target in binary.targets}, set(TARGETS))
        self.assertEqual(sum(binary.architecture == "all" for binary in results), 2)
        self.assertTrue(all(len(binary.targets) == 3 for binary in results if binary.architecture == "all"))
        for binaries in (self.packages[:-1], self.packages[1:], self.packages[:4]):
            with self.assertRaises(Invalid):
                validate_manifest(manifest(binaries), source=SOURCE)
        for asset in ("../evil.deb", "https://evil.example/x.deb", "-bad.deb",
                      "x;.deb", "x..deb", "x.deb\n"):
            with self.subTest(asset=asset), self.assertRaises(Invalid):
                validate_manifest(manifest((replace(self.packages[0], asset=asset), *self.packages[1:])))
        with self.assertRaisesRegex(Invalid, "Duplicate JSON member"):
            validate_manifest(b'{"schema":1,"schema":2}')

    def test_source_declaration_requires_versioned_fields_and_canonical_origin(self):
        self.assertEqual(validate_source_spec(source_spec())["release_tag"], "v1")
        for data in (source_spec(url="https://example.com/acme/boat"), source_spec(name=" "),
                     source_spec(description=""), source_spec(tag="../v1"), source_spec(tag="v1\0"),
                     source_spec(sha256="a" * 64), source_spec(packages=["boat"]),
                     source_spec(schema_version=2), source_spec(schema_version=1.0),
                     source_spec(schema_version=True)):
            with self.subTest(data=data), self.assertRaises(Invalid):
                validate_source_spec(data)

    def test_discovery_requires_default_branch_spec_and_reuses_it_at_same_commit(self):
        self.api.add_release(self.packages, commit=DEFAULT_HEAD)
        self.api.specs.pop((SOURCE.name, DEFAULT_HEAD))
        self.assertEqual(self.sync(dry_run=True), self.empty)
        self.assertIn(f"{SOURCE_SPEC} is missing from default branch", self.events[-1])
        self.assertFalse(self.api.downloads)
        with self.assertRaisesRegex(Invalid, "missing from default branch"):
            self.sync(dry_run=True, require_source_specs=True)
        self.api.specs[SOURCE.name, DEFAULT_HEAD] = source_spec(url="https://github.com/other/boat")
        with self.assertRaisesRegex(Invalid, "URL does not match"):
            self.sync()
        self.api.specs[SOURCE.name, DEFAULT_HEAD] = source_spec()
        state = self.sync()
        self.assertEqual({row["source"]["commit"] for row in state["entries"]}, {DEFAULT_HEAD})

    def test_discovery_checks_the_marker_at_the_tagged_commit(self):
        self.api.add_release(self.packages)
        tagged = (SOURCE.name, self.api.tag_commit(SOURCE.name, "v1"))
        self.api.specs.pop(tagged)
        with self.assertRaisesRegex(Invalid, "missing from the tagged source commit"):
            self.sync()
        self.api.specs[tagged] = source_spec(tag="v2")
        with self.assertRaisesRegex(Invalid, "release_tag does not match"):
            self.sync()
        self.assertFalse(self.api.collections)

    def test_control_metadata_and_checksum_validation(self):
        first = self.packages[0]
        path = self.root / first.asset
        inspect_binary(first, path)  # Filename deliberately omits the internal version.
        for changed in (replace(first, version="2.0"), replace(first, package="different"),
                        replace(first, architecture="arm64"), replace(first, size=first.size + 1),
                        replace(first, sha256="9" * 64)):
            with self.assertRaises(Invalid):
                inspect_binary(changed, path)

    def test_discovery_skips_ineligible_and_dry_run_writes_nothing(self):
        self.api.add_release(self.packages, "draft", state={"draft": True})
        self.api.add_release(self.packages, "prerelease", state={"prerelease": True})
        self.api.add_release(self.packages, "unpublished", state={"published_at": None})
        self.api.add_release(self.packages, "unrelated", manifest_bytes=b"")
        self.api.add_release(self.packages)
        for tag in ("draft", "prerelease", "unpublished", "not-created"):
            self.api.specs[SOURCE.name, DEFAULT_HEAD] = source_spec(tag=tag)
            with self.subTest(tag=tag):
                self.assertEqual(self.sync(dry_run=True), self.empty)
                self.assertIn(f"@{tag}: declared release is not published and stable", self.events[-1])
                self.assertFalse(self.api.downloads)
        self.api.specs[SOURCE.name, DEFAULT_HEAD] = source_spec(tag="unrelated")
        self.assertEqual(self.sync(dry_run=True), self.empty)
        self.assertIn(f"waiting for the upstream build to publish {MANIFEST}", self.events[-1])
        self.api.specs[SOURCE.name, DEFAULT_HEAD] = source_spec()
        self.assertEqual(self.sync(dry_run=True), self.empty)
        self.assertFalse(self.api.collections)
        self.assertEqual(sum(name == MANIFEST for _, name in self.api.downloads), 1)

    def test_published_release_waiting_for_manifest_does_not_block_another_source(self):
        pending = Source("https://github.com/acme/other", 456, frozenset({"other"}))
        _, assets = self.api.add_release((), source=pending, manifest_bytes=b"")
        assets[MANIFEST] = {"state": "starter", "size": 0}
        self.api.add_release(self.packages)
        self.policy = replace(self.policy, sources={pending.url: pending, SOURCE.url: SOURCE})
        state = self.sync()
        self.assertEqual(len(state["entries"]), len(self.packages))
        self.assertTrue(any(line.startswith(f"Pending {pending.name}@v1:") for line in self.events))
        self.assertFalse(any(repo == pending.name for repo, _ in self.api.downloads))

    def test_idempotence_and_resume_after_partial_upload(self):
        self.api.add_release(self.packages)
        self.api.fail = True
        with self.assertRaisesRegex(Invalid, "Upload committed"):
            self.sync()
        self.assertEqual(self.empty["entries"], [])
        self.api.fail = False
        state = self.sync()
        self.assertEqual(self.api.uploads, 8)
        self.assertEqual(len(state["entries"]), 8)
        self.assertEqual(set(self.api.collections), set(SUITES))
        for suite in SUITES:
            assets = self.api.collections[suite][1]
            expected = {binary.filename for binary in self.packages if binary.suite == suite}
            self.assertEqual(set(assets), expected)
        for row in state["entries"]:
            suite = row["binary"]["suite"]
            self.assertEqual(set(row["destinations"]), {suite})
            asset = row["destinations"][suite]
            self.assertEqual(self.api.files[asset["asset_id"]], (self.root / row["binary"]["asset"]).read_bytes())
        self.assertEqual(self.sync(state), state)
        self.assertEqual(self.api.uploads, 8)
        first = state["entries"][0]
        target, asset = next(iter(first["destinations"].items()))
        del self.api.collections[target][1][asset["name"]]
        repaired = self.sync(state)
        self.assertEqual(self.api.uploads, 9)
        self.assertNotEqual(repaired["entries"][0]["destinations"][target]["asset_id"], asset["asset_id"])

    def test_suite_destination_retains_legacy_asset_links(self):
        self.api.add_release(self.packages)
        state = self.sync()
        first = state["entries"][0]
        previous_tag = Binary(**first["binary"]).targets[0]
        previous_url = f"https://github.com/{DESTINATION}/releases/download/{previous_tag}/legacy.deb"
        first["destinations"] = {previous_tag: {"tag": previous_tag, "url": previous_url}}
        updated = self.sync(state, apt_assets={"Packages"})
        self.assertEqual(updated["entries"][0]["destinations"][previous_tag]["url"], previous_url)
        self.assertIn(first["binary"]["suite"], updated["entries"][0]["destinations"])
        self.assertEqual(set(self.api.collections), set(SUITES))

    def test_timestamped_release_uses_short_filenames_and_preserves_existing_pins(self):
        self.api.add_release(self.packages)
        state = self.sync()
        row = state["entries"][0]
        binary = Binary(**row["binary"])
        suite = binary.suite
        destination = row["destinations"][suite]
        assets = self.api.collections[suite][1]
        old_asset = assets.pop(destination["name"])
        legacy_name = f"boat_1.10-1.deb12u1_amd64_{'a' * 64}.deb"
        legacy_url = f"https://github.com/{DESTINATION}/releases/download/{suite}/{legacy_name}"
        assets[legacy_name] = dict(old_asset, name=legacy_name, browser_download_url=legacy_url)
        destination.update(name=legacy_name, url=legacy_url)
        self.assertEqual(self.sync(state), state)
        self.assertEqual(self.api.uploads, len(self.packages))

        timestamped = []
        for previous in self.packages:
            version = previous.version + "+202612021830"
            package = build_package(self.root, version, previous.suite, previous.architecture, previous.package)
            name = f"{package.package}_{version}_{package.architecture}.deb"
            (self.root / package.asset).rename(self.root / name)
            timestamped.append(replace(package, asset=name))
        self.api.add_release(timestamped, "v2")
        updated = self.sync(state)
        self.assertEqual(updated["entries"][0]["destinations"][suite], destination)
        active = [entry for entry in updated["entries"] if entry["active"]]
        self.assertEqual({entry["destinations"][entry["binary"]["suite"]]["name"] for entry in active},
                         {package.asset for package in timestamped})
        self.assertEqual(self.sync(updated), updated)

    def test_flat_indexes_use_all_architectures_in_each_suite_release(self):
        self.api.add_release(self.packages)
        state = self.sync()
        with patch.object(cli, "report"):
            cli.publish_apt(self.api, state, None, 1024**2, self.root)

        for suite, (_, assets) in self.api.collections.items():
            with self.subTest(suite=suite):
                index = self.api.files[assets["Packages"]["id"]]
                self.assertEqual(gzip.decompress(self.api.files[assets["Packages.gz"]["id"]]), index)
                self.assertEqual(
                    {line.split(": ", 1)[1] for line in index.decode().splitlines() if line.startswith("Filename: ")},
                    {binary.filename for binary in self.packages if binary.suite == suite},
                )
                for architecture in (*ARCHITECTURES, "all"):
                    self.assertEqual(index.count(f"Architecture: {architecture}\n".encode()), 1)
                self.assertNotIn("InRelease", assets)

        bookworm_assets = self.api.collections["bookworm"][1]
        signed_index = self.api.asset(DESTINATION, "bookworm", "Packages", b"signed index")
        bookworm_assets.update(Packages=signed_index, InRelease=self.api.asset(
            DESTINATION, "bookworm", "InRelease", b"signature"))
        with patch.object(cli, "report"):
            cli.publish_apt(self.api, state, None, 1024**2, self.root)
        self.assertEqual(bookworm_assets["Packages"], signed_index)

    def test_incomplete_corrupt_and_destination_conflicts_keep_catalog(self):
        _, assets = self.api.add_release(self.packages)
        first = self.packages[0]
        saved = assets.pop(first.asset)
        with self.assertRaisesRegex(Invalid, "Missing"):
            self.sync()
        assets[first.asset] = saved
        data = self.api.files[saved["id"]]
        self.api.files[saved["id"]] = data[:-1]
        with self.assertRaisesRegex(Invalid, "size"):
            self.sync()
        self.api.files[saved["id"]] = b"z" + data[1:]
        with self.assertRaisesRegex(Invalid, "checksum"):
            self.sync()
        self.assertFalse(self.api.collections)
        self.api.files[saved["id"]] = data
        state = self.sync()
        target = first.suite
        self.api.collections[target][1][first.filename]["digest"] = "sha256:" + "c" * 64
        with self.assertRaisesRegex(Invalid, "conflicts"):
            self.sync(state)
        self.assertEqual(self.api.uploads, 8)

    def test_ownership_and_repository_id_collision(self):
        self.api.add_release(self.packages)
        state = self.sync()
        claimant = Source("https://github.com/second/boat", 456, SOURCE.packages)
        self.api.add_release(self.packages, source=claimant)
        self.policy = replace(self.policy, sources={claimant.url: claimant})
        with self.assertRaisesRegex(Invalid, "Ownership conflict"):
            self.sync(state)
        self.api.repo_ids[claimant.name] = 789
        with self.assertRaisesRegex(Invalid, "identity changed"):
            self.sync(state)

    def test_debian_version_order_and_conflicting_identity(self):
        self.assertLess(compare_versions("1.9", "1.10"), 0)
        self.assertLess(compare_versions("1.10~rc1", "1.10"), 0)
        self.assertLess(compare_versions("0.4.1+ci21~bookworm", "0.4.2-1.deb12u1"), 0)
        self.assertLess(compare_versions("0.1.4-1", "0.1.5-1.deb13u1"), 0)
        current = Release(SOURCE, 1, "old-tag", COMMIT, self.packages, {})
        old = Release(SOURCE, 20, "new-tag", COMMIT,
                      tuple(replace(binary, version="1.9") for binary in self.packages), {})
        self.assertEqual(select([old, current], self.empty, self.policy), current)
        self.api.add_release(self.packages)
        state = self.sync()
        self.assertIsNone(select([old], state, self.policy))
        conflicting = replace(current, release_id=2, packages=(
            replace(self.packages[0], sha256="1" * 64), *self.packages[1:]))
        with self.assertRaisesRegex(Invalid, "Different bytes"):
            select([current, conflicting], self.empty, self.policy)

    def test_equivalent_version_spellings_are_rejected_before_first_import(self):
        current = Release(SOURCE, 1, "first", COMMIT,
                          tuple(replace(binary, version="1.0") for binary in self.packages), {})
        equivalent = Release(SOURCE, 2, "second", COMMIT,
                             tuple(replace(binary, version="1.0-0") for binary in self.packages), {})
        with self.assertRaisesRegex(Invalid, "Debian-equivalent"):
            select([current, equivalent], self.empty, self.policy)

    def test_capacity_is_checked_before_creating_or_uploading_releases(self):
        self.api.add_release(self.packages)
        with patch("mirror.importer.MAX_RELEASE_ASSETS", 3):
            with self.assertRaisesRegex(Invalid, "capacity"):
                self.sync()
        self.assertFalse(self.api.collections)
        self.assertEqual(self.api.uploads, 0)

    def test_new_release_advances_active_versions_and_preserves_old_urls(self):
        self.api.add_release(self.packages)
        state = self.sync()
        self.api.specs[SOURCE.name, DEFAULT_HEAD] = source_spec(tag="v2")
        self.assertEqual(self.sync(state), state)
        newer = tuple(build_package(self.root, "1.11", binary.suite, binary.architecture, binary.package)
                      for binary in self.packages)
        self.api.add_release(newer, "v2")
        updated = self.sync(state)
        self.assertEqual(self.api.uploads, 16)
        self.assertEqual(len(updated["entries"]), 16)
        for original, historical in zip(state["entries"], updated["entries"][:8]):
            self.assertEqual(historical, {**original, "active": False})
        self.assertTrue(all(row["active"] and row["binary"]["version"] == "1.11"
                            for row in updated["entries"][8:]))

    def test_withdrawal_allows_a_coherent_update_without_retired_package(self):
        self.api.add_release(self.packages)
        state = self.sync()
        remaining = replace(SOURCE, packages=frozenset({"boat"}))
        self.policy = replace(self.policy, sources={remaining.url: remaining},
                              withdrawn=frozenset({"boat-session"}))
        newer = tuple(build_package(self.root, "1.11", binary.suite, binary.architecture, binary.package)
                      for binary in self.packages if binary.package == "boat")
        self.api.add_release(newer, "v2", source=remaining)
        updated = self.sync(state)
        self.assertEqual(self.api.uploads, 14)
        self.assertEqual(sum(row["active"] for row in updated["entries"]), 6)
        self.assertEqual(len(updated["entries"]), 14)

    def test_removal_retains_entries_and_explicit_withdrawal_only_changes_activity(self):
        self.api.add_release(self.packages)
        state = self.sync()
        self.policy = replace(self.policy, sources={})
        self.assertEqual(self.sync(state), state)
        self.policy = replace(self.policy, withdrawn=frozenset({"boat-session"}))
        withdrawn = self.sync(state)
        self.assertEqual(len(withdrawn["entries"]), len(state["entries"]))
        self.assertTrue(all(row["active"] == (row["binary"]["package"] == "boat")
                            for row in withdrawn["entries"]))
        self.assertEqual(self.api.uploads, 8)

    def test_apt_refresh_and_signing_use_only_the_last_accepted_catalog(self):
        self.api.add_release(self.packages)
        state = self.sync()
        signer = object()
        for command in ("refresh-apt", "sign-apt"):
            args = SimpleNamespace(command=command, registry=ROOT / "repositories.txt",
                                   policy=ROOT / "policy.json")
            with (self.subTest(command=command),
                  patch.dict(os.environ, {"GITHUB_TOKEN": "fixture-token"}),
                  patch.object(cli, "GitHub") as api,
                  patch.object(cli, "require_reviewed_checkout", return_value="main"),
                  patch.object(cli, "synchronize") as discover_and_import,
                  patch.object(cli, "publish_apt") as publish_metadata,
                  patch.object(cli.apt.Config, "from_environment", return_value=signer),
                  patch.object(catalog, "git", return_value=REVISION),
                  patch.object(catalog, "load", return_value=("accepted", state)),
                  patch.object(catalog, "head", return_value="accepted")):
                api.return_value.repository.return_value = {
                    "id": cli.DESTINATION_ID, "default_branch": "main"}
                cli.run(args)
                discover_and_import.assert_not_called()
                publish_metadata.assert_called_once_with(api.return_value, state, signer, ANY, ANY,
                                                         require_suites=command == "sign-apt")

    def test_sign_apt_requires_a_signing_key_and_both_accepted_suites(self):
        args = SimpleNamespace(command="sign-apt", registry=ROOT / "repositories.txt",
                               policy=ROOT / "policy.json")
        with (patch.dict(os.environ, {"GITHUB_TOKEN": "fixture-token"}),
              patch.object(cli, "GitHub") as api,
              patch.object(cli, "require_reviewed_checkout", return_value="main"),
              patch.object(cli.apt.Config, "from_environment", return_value=None) as signing_config,
              patch.object(catalog, "git", return_value=REVISION),
              patch.object(catalog, "load", return_value=(None, self.empty)) as load_catalog,
              patch.object(catalog, "head", return_value=None)):
            api.return_value.repository.return_value = {
                "id": cli.DESTINATION_ID, "default_branch": "main"}
            with self.assertRaisesRegex(Invalid, "APT_SIGNING_KEY secret"):
                cli.run(args)
            load_catalog.assert_not_called()
            signing_config.return_value = object()
            with self.assertRaisesRegex(Invalid, "Import the suite packages before signing APT.*bookworm, trixie"):
                cli.run(args)
            api.return_value.replace_asset.assert_not_called()

    def test_catalog_exact_ref_lease_prevents_stale_promotion(self):
        remote = self.root / "catalog.git"
        clone = self.root / "clone"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(remote), str(clone)], check=True, capture_output=True)
        old_cwd = os.getcwd()
        try:
            os.chdir(clone)
            self.assertEqual(catalog.load(), (None, self.empty))
            first = deepcopy(self.empty)
            first["registry_revision"] = "first"
            commit = catalog.save(None, first)
            self.assertEqual(catalog.load(), (commit, first))
            latest = {**first, "registry_revision": "latest"}
            second = catalog.save(commit, latest)
            with self.assertRaisesRegex(Invalid, "git push failed"):
                catalog.save(commit, {**first, "registry_revision": "stale"})
            self.assertEqual(catalog.load(), (second, latest))
        finally:
            os.chdir(old_cwd)
