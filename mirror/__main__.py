"""Registry and release mirror maintainer commands."""

import argparse
from pathlib import Path
import os
import subprocess
import sys
from tempfile import TemporaryDirectory

from . import apt, catalog
from .contract import Invalid, ROOT, TARGETS, inspect_binary, load_policy, validate_manifest, validate_source_spec
from .github import GitHub, GitHubError, MAX_RELEASE_ASSETS
from .importer import synchronize

DESTINATION = "EmbarcOS/embarcos-repo-deb"
DESTINATION_ID = 1480930277


def report(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        # Treat release tags, filenames and API diagnostics as Markdown data.
        line = " ".join(message.splitlines()).replace("`", "'")
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(f"- `{line}`\n")


class AptTarget:
    def __init__(self, api, release_id, scratch):
        self.api = api
        self.release_id = release_id
        self.scratch = scratch

    def read(self, name):
        assets = self.api.assets(DESTINATION, self.release_id)
        asset = assets.get(name)
        if not asset or asset.get("state") == "starter":
            return None
        path = self.scratch / "metadata-read"
        self.api.download(DESTINATION, asset, path, max_bytes=apt.MAX_JOURNAL_BYTES)
        return path.read_bytes()

    def replace(self, name, data):
        path = self.scratch / "metadata-upload"
        path.write_bytes(data)
        self.api.replace_asset(DESTINATION, self.release_id, path, name=name)


def publish_apt(api, state, config, maximum, directory):
    for tag in TARGETS:
        rows = [row for row in state["entries"] if row["active"] and tag in row["destinations"]]
        with TemporaryDirectory(dir=directory) as target_directory:
            target_path = Path(target_directory)
            release = api.find_release(DESTINATION, tag)
            if release is None:
                if rows:
                    raise Invalid(f"Cannot build APT metadata for missing collection {tag}")
                continue
            api.writable_release(release, DESTINATION, tag)
            assets = api.assets(DESTINATION, release["id"])
            if not rows and not apt.APT_ASSETS.intersection(assets):
                continue
            if len(assets) + len(apt.APT_ASSETS - assets.keys()) > MAX_RELEASE_ASSETS:
                raise Invalid(f"Insufficient release capacity for signed metadata in {tag}")
            if sum(row["binary"]["size"] for row in rows) > maximum:
                raise Invalid(f"APT staging exceeds the byte limit for {tag}")
            packages = []
            for number, row in enumerate(rows):
                binary = row["binary"]
                destination = row["destinations"][tag]
                asset = assets.get(destination["name"])
                if (binary["suite"] != tag.split("-", 1)[0] or destination["release_id"] != release["id"]
                        or not asset or asset.get("id") != destination["asset_id"]):
                    raise Invalid(f"Catalog asset is missing or changed in {tag}: {destination['name']}")
                path = target_path / f"{number}.deb"
                api.download(DESTINATION, asset, path, max_bytes=binary["size"], sha256=binary["sha256"])
                packages.append(apt.IndexedPackage(
                    path, destination["name"], binary["package"], binary["version"],
                    binary["architecture"], binary["size"], binary["sha256"],
                ))
            target = AptTarget(api, release["id"], target_path)
            fingerprint = apt.publish(tag, packages, target_path, config, target)
            report(f"Signed APT metadata verified for {tag} ({fingerprint})")


def require_reviewed_checkout(api, repository, revision):
    branch = repository["default_branch"]
    if catalog.git("rev-parse", "--show-toplevel") != str(ROOT):
        raise Invalid("Run publication from the registry repository root")
    remotes = [catalog.git("remote", "get-url", "--all", "origin"),
               catalog.git("remote", "get-url", "--push", "--all", "origin")]
    if any(remote.lower().removesuffix(".git") != f"https://github.com/{DESTINATION.lower()}"
           for remote in remotes):
        raise Invalid("Catalog origin must be the canonical EmbarcOS GitHub repository")
    branch_head = api.default_head(DESTINATION, branch)
    if branch_head != revision:
        raise Invalid("Publication requires the latest admitted default branch; retry from its current head")
    if catalog.git("status", "--porcelain", "--untracked-files=no"):
        raise Invalid("Publication requires a clean tracked working tree")
    return branch


def run(args):
    if args.command == "validate-spec":
        spec = validate_source_spec(args.path.read_bytes())
        report(f"Validated {spec['repository']} declaration for {len(spec['packages'])} packages")
        return

    if args.command == "validate-manifest":
        raw, binaries = validate_manifest(args.path.read_bytes())
        if args.artifacts:
            for binary in binaries:
                inspect_binary(binary, args.artifacts / binary.asset)
        report(f"Validated {raw['repository']}@{raw['tag']} ({len(binaries)} binaries)")
        return

    policy = load_policy(args.registry, args.policy)
    if args.command == "validate-registry":
        report(f"Validated {len(policy.sources)} admitted repositories")
        return

    refresh = args.command == "refresh-apt"
    dry_run = not refresh and args.dry_run
    token = os.environ.get("GITHUB_TOKEN")
    api = GitHub(token)
    repository = api.repository(DESTINATION)
    if repository["id"] != DESTINATION_ID:
        raise Invalid("Central GitHub repository identity changed")
    revision = catalog.git("rev-parse", "HEAD")
    branch = repository["default_branch"]
    config = None
    if not dry_run:
        if not token:
            raise Invalid("Publication requires a write-enabled GITHUB_TOKEN")
        if args.registry != ROOT / "repositories.txt" or args.policy != ROOT / "policy.json":
            raise Invalid("Publication only accepts the reviewed registry and policy files")
        branch = require_reviewed_checkout(api, repository, revision)
        config = apt.Config.from_environment()

    expected, previous = catalog.load()
    with TemporaryDirectory(prefix="embarcos-mirror-") as temporary:
        directory = Path(temporary)
        if refresh:
            if config is None:
                report("Signed APT is inactive")
            elif catalog.head() != expected:
                raise Invalid("Catalog changed before APT refresh; retry synchronization")
            else:
                publish_apt(api, previous, config, policy.max_stage_bytes, directory)
            return
        state = synchronize(
            api, policy, previous, directory, DESTINATION, branch, revision,
            project=args.project, dry_run=args.dry_run, report=report,
            apt_assets=apt.APT_ASSETS if config else (),
            require_source_specs=args.require_source_specs,
        )
        if args.dry_run:
            return
        if state != previous:
            require_reviewed_checkout(api, repository, revision)
            expected = catalog.save(expected, state)
            report(f"Published catalog {expected}")
        else:
            report("Catalog unchanged")
        if config:
            if catalog.head() != expected:
                raise Invalid("Catalog changed before APT publication; retry synchronization")
            # Release package staging is finished. Give APT its own byte budget.
            for path in directory.glob("package-*.deb"):
                path.unlink()
            publish_apt(api, state, config, policy.max_stage_bytes, directory)
        else:
            report("Signed APT is inactive")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=ROOT / "repositories.txt")
    parser.add_argument("--policy", type=Path, default=ROOT / "policy.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate-registry")
    spec = sub.add_parser("validate-spec", help="validate a tracked Debian package declaration")
    spec.add_argument("path", type=Path)
    manifest = sub.add_parser("validate-manifest")
    manifest.add_argument("path", type=Path)
    manifest.add_argument("--artifacts", type=Path, help="also inspect matching local .deb files")
    sync = sub.add_parser("sync")
    sync.add_argument("--project", help="an admitted GitHub URL or owner/name")
    sync.add_argument("--dry-run", action="store_true", help="verify selected releases without writes")
    sync.add_argument("--require-source-specs", action="store_true",
                      help="fail if a source lacks the required default-branch declaration")
    sub.add_parser("refresh-apt", help="refresh only the accepted catalog's signed metadata")
    args = parser.parse_args()
    try:
        run(args)
    except (Invalid, GitHubError, apt.AptError, OSError, subprocess.TimeoutExpired) as exc:
        report(f"Failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
