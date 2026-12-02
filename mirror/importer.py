"""Plan coherent version selection, verify binaries and advance the release catalog."""

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import cmp_to_key
from urllib.parse import unquote, urlsplit

from .contract import (
    MANIFEST, MAX_MANIFEST_BYTES, MAX_SPEC_BYTES, SOURCE_SPEC, Binary, Invalid, Source,
    check_manifest_spec, compare_versions, inspect_binary, validate_manifest, validate_source_spec,
)
from .github import MAX_RELEASE_ASSETS


@dataclass(frozen=True)
class Release:
    source: Source
    release_id: int
    tag: str
    commit: str
    packages: tuple[Binary, ...]
    assets: dict

    @property
    def versions(self):
        return {(binary.package, target): binary.version
                for binary in self.packages for target in binary.targets}


def discover(api, source, directory, report, *, require_source_specs):
    actual = api.repository(source.name)
    if actual.get("id") != source.id or actual.get("full_name", "").lower() != source.name:
        raise Invalid(f"Repository identity changed for {source.url}")
    branch = actual["default_branch"]
    head = api.default_head(source.name, branch)
    data = api.root_file(source.name, head, SOURCE_SPEC, max_bytes=MAX_SPEC_BYTES)
    if data is None:
        message = f"{source.name}: {SOURCE_SPEC} is missing from default branch {branch}"
        if require_source_specs:
            raise Invalid(message)
        report(f"Pending {message}")
        return None
    try:
        current_spec = validate_source_spec(data, source=source)
        if current_spec["packages"].keys() != source.packages:
            raise Invalid(f"Package names in {SOURCE_SPEC} do not match the reviewed registry policy")
    except Invalid as exc:
        raise Invalid(f"{source.name}@{branch}: {exc}") from exc

    releases = []
    skipped = 0
    for release in api.releases(source.name):
        if release["draft"] or release["prerelease"] or not release.get("published_at"):
            skipped += 1
            continue
        assets = api.assets(source.name, release["id"])
        if MANIFEST not in assets:
            skipped += 1
            continue
        tag = release["tag_name"]
        try:
            commit = api.tag_commit(source.name, tag)
            if commit == head:
                spec = current_spec
            else:
                data = api.root_file(source.name, commit, SOURCE_SPEC, max_bytes=MAX_SPEC_BYTES)
                if data is None:
                    raise Invalid(f"{SOURCE_SPEC} is missing from the tagged source commit")
                spec = validate_source_spec(data, source=source)
            manifest_path = directory / MANIFEST
            api.download(source.name, assets[MANIFEST], manifest_path, max_bytes=MAX_MANIFEST_BYTES)
            _, binaries = validate_manifest(manifest_path.read_bytes(), source=source, tag=tag, commit=commit)
            check_manifest_spec(binaries, spec)
            for binary in binaries:
                asset = assets.get(binary.asset)
                if not asset or asset.get("state") != "uploaded" or asset.get("size") != binary.size:
                    raise Invalid(f"Missing, incomplete or size-mismatched release asset {binary.asset}")
                destination_href(asset, source.name, tag)
                digest = asset.get("digest")
                if digest and digest != f"sha256:{binary.sha256}":
                    raise Invalid(f"GitHub digest disagrees for {binary.asset}")
        except Invalid as exc:
            raise Invalid(f"{source.name}@{tag}: {exc}") from exc
        releases.append(Release(source, release["id"], tag, commit, binaries, assets))
    return releases, skipped


def _dominates(left, right):
    return (right.keys() <= left.keys() and
            all(compare_versions(left[key], value) >= 0 for key, value in right.items()))


def _reject_equivalent_versions(versions):
    for key, spellings in versions.items():
        ordered = sorted(spellings, key=cmp_to_key(compare_versions))
        for left, right in zip(ordered, ordered[1:]):
            if compare_versions(left, right) == 0:
                raise Invalid(f"Debian-equivalent version spelling for {key}: {left}, {right}")


def select(releases, catalog, policy):
    if not releases:
        return None
    source = releases[0].source
    floor = {}
    observed = {}
    for row in catalog["entries"]:
        binary = Binary(**row["binary"])
        observed[binary.identity] = binary.sha256
        owner = catalog["owners"].get(binary.package)
        transfer = policy.ownership_transfers.get(binary.package)
        ours = owner == source.id or transfer == {"from": owner, "to": source.id}
        if not ours or row["source"]["repository_id"] != owner:
            continue
        for target in binary.targets:
            key = binary.package, target
            current = floor.get(key)
            if current is None or compare_versions(binary.version, current) > 0:
                floor[key] = binary.version
    candidates = []
    versions = {key: {version} for key, version in floor.items()}
    transfer_packages = {pkg for pkg, change in policy.ownership_transfers.items()
                         if change["to"] == source.id and catalog["owners"].get(pkg) == change["from"]}
    required = {key: version for key, version in floor.items() if key[0] not in policy.withdrawn}
    for release in releases:
        active_versions = {key: version for key, version in release.versions.items()
                           if key[0] not in policy.withdrawn}
        for key, version in active_versions.items():
            versions.setdefault(key, set()).add(version)
        for binary in release.packages:
            if observed.setdefault(binary.identity, binary.sha256) != binary.sha256:
                raise Invalid(f"Different bytes for package identity {binary.identity!r}")
        if not _dominates(active_versions, required):
            continue
        if any(key in floor and key[0] in transfer_packages
               and compare_versions(version, floor[key]) <= 0
               for key, version in active_versions.items()):
            continue
        candidates.append((release, active_versions))
    _reject_equivalent_versions(versions)
    if not candidates:
        return None
    highest = [release for release, versions in candidates
               if all(_dominates(versions, other) for _, other in candidates)]
    if not highest:
        tags = ", ".join(release.tag for release, _ in candidates)
        raise Invalid(f"{source.name} has incomparable package versions across releases: {tags}")
    # Equal package versions and identities can be republished on multiple tags.
    return min(highest, key=lambda release: release.release_id)


@dataclass(frozen=True)
class Item:
    release: Release
    binary: Binary

    @property
    def asset(self):
        return self.release.assets[self.binary.asset]

    def stage(self, api, path):
        api.download(self.release.source.name, self.asset, path,
                     max_bytes=self.binary.size, sha256=self.binary.sha256)
        inspect_binary(self.binary, path)


def plan(api, policy, state, directory, project, report, *, require_source_specs):
    sources = policy.sources.values()
    if project:
        sources = [source for source in sources if project in (source.name, source.url)]
        if not sources:
            raise Invalid(f"Requested project is not admitted: {project!r}")
    owners = dict(state["owners"])
    planned = []
    for source in sources:
        discovery = discover(api, source, directory, report, require_source_specs=require_source_specs)
        if discovery is None:
            continue
        releases, skipped = discovery
        if skipped:
            report(f"Skipped {skipped} unrelated, draft or prerelease releases for {source.name}")
        release = select(releases, state, policy)
        if release is None:
            reason = (f"{SOURCE_SPEC} verified; no manifest-bearing stable release"
                      if not releases else "no release reaches all accepted versions")
            report(f"Pending {source.name}: {reason}")
            continue
        report(f"Selected {source.name}@{release.tag} ({len(release.packages)} binaries)")
        for binary in release.packages:
            if binary.package not in source.packages and binary.package not in policy.withdrawn:
                raise Invalid(f"{source.name}@{release.tag}: package {binary.package} is not admitted in policy")
            previous = owners.get(binary.package)
            if previous not in (None, source.id):
                transfer = policy.ownership_transfers.get(binary.package)
                if (transfer != {"from": previous, "to": source.id}
                        or any(existing.id == previous for existing in policy.sources.values())):
                    raise Invalid(f"Ownership conflict for {binary.package}: {previous} vs {source.id}")
            owners[binary.package] = source.id
            if binary.package not in policy.withdrawn:
                planned.append(Item(release, binary))
    # Exercise the same destination collision and capacity logic for dry-runs.
    if sum(item.binary.size for item in planned) > policy.max_stage_bytes:
        raise Invalid("Selected binaries exceed the configured staging limit")
    claims = {}
    for item in planned:
        for tag in item.binary.targets:
            key = tag, item.binary.filename.lower()
            previous = claims.setdefault(key, item.binary.identity)
            if previous != item.binary.identity:
                raise Invalid(f"Destination name collision for {tag}/{item.binary.filename}")
    return planned, owners


def destination_href(asset, repository, tag):
    url = asset.get("browser_download_url", "")
    relative = urlsplit(url)
    prefix = f"/{repository}/releases/download/"
    path = unquote(relative.path)
    if (relative.scheme != "https" or relative.netloc.lower() != "github.com"
            or relative.query or relative.fragment or path[:len(prefix)].lower() != prefix.lower()
            or path[len(prefix):] != f"{tag}/{asset['name']}"):
        raise Invalid(f"Unexpected published asset URL for {tag}/{asset['name']}")
    return url

def preflight(api, destination, items, directory, apt_assets=(), apt_targets=()):
    by_target = {tag: {} for tag in apt_targets}
    for item in items:
        for tag in item.binary.targets:
            by_target.setdefault(tag, {})[item.binary.filename] = item.binary
    releases = {}
    for tag, binaries in by_target.items():
        release = api.find_release(destination, tag)
        assets = api.assets(destination, release["id"]) if release else {}
        occupied = {}
        for name in assets:
            if name.lower() in occupied:
                raise Invalid(f"Ambiguous case-folded asset name in {tag}: {name}")
            occupied[name.lower()] = name
        if release and (release.get("immutable") or release["draft"] or release["prerelease"]):
            raise Invalid(f"{tag} must be a published, mutable release")
        names = set(binaries) | set(apt_assets)
        if len(assets) + len(names - assets.keys()) > MAX_RELEASE_ASSETS:
            raise Invalid(f"Release capacity exhausted in {tag}; keep old assets and rotate explicitly")
        for name in names:
            if name.lower() in occupied and name not in assets:
                raise Invalid(f"Asset case collision in {tag}: {name}")
        for name, binary in binaries.items():
            if name in assets:
                asset = assets[name]
                if asset.get("state") == "starter" and asset.get("size") == 0:
                    continue
                if asset.get("state") != "uploaded" or asset.get("size") != binary.size:
                    raise Invalid(f"Existing asset conflicts in {tag}: {name}")
                digest = asset.get("digest")
                if digest:
                    if digest != f"sha256:{binary.sha256}":
                        raise Invalid(f"Existing asset conflicts in {tag}: {name}")
                else:
                    check = directory / "destination-check"
                    api.download(destination, asset, check, max_bytes=binary.size, sha256=binary.sha256)
                    check.unlink()
        releases[tag] = (release, assets)
    return releases


def synchronize(api, policy, state, directory, destination, branch, revision,
                *, project=None, dry_run=False, report=print, apt_assets=(), require_source_specs=False):
    items, owners = plan(api, policy, state, directory, project, report,
                         require_source_specs=require_source_specs)
    apt_targets = set()
    if apt_assets:
        for row in state["entries"]:
            if row["active"]:
                apt_targets.update(row["destinations"])
    releases = preflight(api, destination, items, directory, apt_assets, sorted(apt_targets))
    staged = []
    for position, item in enumerate(items):
        path = directory / f"package-{position}.deb"
        item.stage(api, path)
        staged.append((item, path))

    if dry_run:
        for tag, (_, assets) in releases.items():
            binaries = [item.binary for item in items if tag in item.binary.targets]
            uploads = sum(assets.get(binary.filename, {}).get("state") != "uploaded" for binary in binaries)
            report(f"Dry run {tag}: {uploads} to upload, {len(binaries) - uploads} already verified")
        return state

    updated = deepcopy(state)
    updated["owners"] = owners
    history = {Binary(**row["binary"]).identity: row for row in updated["entries"]}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for tag, (release, assets) in releases.items():
        if release is None:
            release = api.ensure_release(destination, tag, branch)
            releases[tag] = release, assets

    for item, path in staged:
        binary = item.binary
        row = history.get(binary.identity)
        if row is None:
            row = {
                "binary": asdict(binary), "active": True, "destinations": {},
                "registry_revision": revision, "imported_at": now,
                "source": {
                    "repository": item.release.source.url,
                    "repository_id": item.release.source.id,
                    "release_id": item.release.release_id,
                    "tag": item.release.tag, "commit": item.release.commit,
                    "asset_id": item.asset["id"],
                    "asset_url": destination_href(item.asset, item.release.source.name, item.release.tag),
                },
            }
            updated["entries"].append(row)
            history[binary.identity] = row
        for tag in binary.targets:
            release, existing = releases[tag]
            if existing.get(binary.filename, {}).get("state") == "uploaded":
                asset = existing[binary.filename]
                report(f"Skipped {tag}/{binary.filename}: identical")
            else:
                asset = api.ensure_asset(destination, release["id"], path,
                                         name=binary.filename, sha256=binary.sha256)
                report(f"Imported {tag}/{binary.filename}")
            row["destinations"][tag] = {
                "release_id": release["id"], "asset_id": asset["id"],
                "tag": tag, "name": asset["name"], "url": destination_href(asset, destination, tag),
            }

    selected = {item.binary.identity for item in items}
    streams = {(item.binary.package, item.binary.suite) for item in items}
    for identity, row in history.items():
        suite, package, _, _ = identity
        if package in policy.withdrawn:
            row["active"] = False
        elif (package, suite) in streams:
            row["active"] = identity in selected

    if updated["entries"] or state["entries"]:
        updated["registry_revision"] = revision
    return updated
