"""Validate the reviewed registry and the v1 binary release contract."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache, lru_cache
from hashlib import file_digest as digest, sha256
import json
from pathlib import Path
import re
import subprocess

from jsonschema import Draft202012Validator

SUITES = ("bookworm", "trixie")
ARCHITECTURES = ("amd64", "arm64", "armhf")
TARGETS = tuple(f"{suite}-{arch}" for suite in SUITES for arch in ARCHITECTURES)
ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "schema" / "debian-packages.schema.json"
SPEC_SCHEMA = ROOT / "schema" / "embarcos-pkg.schema.json"
REPO_URL = re.compile(
    r"https://github\.com/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)/([a-z0-9_.-]{1,100})"
)
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]+")
ASSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\.deb")
HASH = re.compile(r"[0-9a-f]{64}")
GIT_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
MANIFEST = "debian-packages.json"
SOURCE_SPEC = "embarcos-pkg.json"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_SPEC_BYTES = 16 * 1024


class Invalid(ValueError):
    """Rejected input, package, or release state."""


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid(f"Duplicate JSON member {key!r}")
        result[key] = value
    return result


def read_json(data):
    try:
        return json.loads(data, object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise Invalid(f"Invalid JSON: {exc}") from exc


def repository_name(url):
    match = REPO_URL.fullmatch(url) if isinstance(url, str) else None
    if not match or match[2] in {".", ".."} or match[2].endswith(".git"):
        raise Invalid(f"Expected canonical lower-case GitHub repository URL, got {url!r}")
    if "--" in match[1]:
        raise Invalid(f"Invalid GitHub owner in {url!r}")
    return f"{match[1]}/{match[2]}"


@dataclass(frozen=True)
class Source:
    url: str
    id: int
    packages: frozenset[str]

    @property
    def name(self):
        return repository_name(self.url)


@dataclass(frozen=True)
class Policy:
    sources: dict[str, Source]
    ownership_transfers: dict[str, dict[str, int]]
    withdrawn: frozenset[str]
    max_stage_bytes: int


def _package_set(items):
    if (not isinstance(items, list)
            or any(not isinstance(name, str) or not PACKAGE.fullmatch(name) for name in items)
            or len(items) != len(set(items))):
        raise Invalid("Expected a list of unique Debian package names")
    return frozenset(items)


def _id(value):
    return type(value) is int and value > 0


def load_policy(registry, configuration):
    urls = []
    for number, line in enumerate(registry.read_text(encoding="utf-8").splitlines(), 1):
        url = re.split(r"(?:^|\s+)#", line, maxsplit=1)[0].strip()
        if not url:
            continue
        try:
            repository_name(url)
        except Invalid as exc:
            raise Invalid(f"{registry.name}:{number}: {exc}") from exc
        if url in urls:
            raise Invalid(f"{registry.name}:{number}: duplicate source {url}")
        urls.append(url)

    raw = read_json(configuration.read_bytes())
    if not isinstance(raw, dict) or set(raw) != {
            "suites", "architectures", "sources", "ownership_transfers", "withdrawn",
            "max_stage_bytes"}:
        raise Invalid("Unexpected policy keys")
    if raw["suites"] != list(SUITES) or raw["architectures"] != list(ARCHITECTURES):
        raise Invalid("v1 policy requires the full six-target matrix")
    if not isinstance(raw["sources"], dict) or not set(urls) <= raw["sources"].keys():
        raise Invalid("Every admitted repository needs a reviewed numeric ID and package list")
    sources = {}
    known_ids = set()
    for url, settings in raw["sources"].items():
        repository_name(url)
        if (not isinstance(settings, dict) or set(settings) != {"id", "packages"}
                or not _id(settings["id"]) or settings["id"] in known_ids):
            raise Invalid(f"Invalid or duplicate source policy: {url!r}")
        known_ids.add(settings["id"])
        packages = _package_set(settings["packages"])
        if not packages:
            raise Invalid(f"Declare at least one required package for {url}")
        if url in urls:
            sources[url] = Source(url, settings["id"], packages)
    transfers = raw["ownership_transfers"]
    if not isinstance(transfers, dict):
        raise Invalid("ownership_transfers must be a mapping")
    _package_set(list(transfers))
    for transfer in transfers.values():
        if (not isinstance(transfer, dict) or set(transfer) != {"from", "to"}
                or not all(_id(value) for value in transfer.values())
                or transfer["from"] == transfer["to"]):
            raise Invalid("A transfer requires distinct previous and new repository IDs")
    maximum = raw["max_stage_bytes"]
    if type(maximum) is not int or not 1 <= maximum <= 64 * 1024**3:
        raise Invalid("Invalid staging byte limit")
    return Policy(sources, transfers, _package_set(raw["withdrawn"]), maximum)


@cache
def _validator(schema):
    return Draft202012Validator(read_json(schema.read_bytes()))


def _validate_json(data, schema, label):
    raw = read_json(data)
    error = next(_validator(schema).iter_errors(raw), None)
    if error is not None:
        location = ".".join(map(str, error.absolute_path)) or label
        raise Invalid(f"{location}: {error.message[:300]}")
    return raw


def validate_source_spec(data, *, source=None):
    if len(data) > MAX_SPEC_BYTES:
        raise Invalid(f"{SOURCE_SPEC} exceeds 16 KiB")
    raw = _validate_json(data, SPEC_SCHEMA, SOURCE_SPEC)
    repository_name(raw["repository"])
    if type(raw["schema"]) is not int:
        raise Invalid(f"{SOURCE_SPEC} requires an integer schema version")
    for name in raw["packages"]:
        if not PACKAGE.fullmatch(name) or name.endswith("-dbgsym"):
            raise Invalid(f"Invalid runtime package name in {SOURCE_SPEC}: {name!r}")
    if source and raw["repository"] != source.url:
        raise Invalid(f"{SOURCE_SPEC} repository does not match {source.url}")
    return raw


def check_manifest_spec(binaries, spec):
    kinds = defaultdict(set)
    for binary in binaries:
        kinds[binary.package].add("all" if binary.architecture == "all" else "any")
    expected = {package: {kind} for package, kind in spec["packages"].items()}
    if kinds != expected:
        raise Invalid(f"Release package names or architecture classes disagree with {SOURCE_SPEC}")


@lru_cache(maxsize=8192)
def check_version(version):
    result = subprocess.run(["dpkg", "--validate-version", version], capture_output=True,
                            text=True, timeout=10, check=False)
    if result.returncode:
        raise Invalid(f"Invalid Debian version {version!r}")


@lru_cache(maxsize=8192)
def compare_versions(left, right):
    if left == right:
        return 0
    for operator, comparison in (("lt", -1), ("gt", 1)):
        result = subprocess.run(["dpkg", "--compare-versions", left, operator, right],
                                capture_output=True, text=True, timeout=10, check=False)
        if result.returncode == 0:
            return comparison
        if result.returncode != 1:
            raise Invalid(f"Unable to compare Debian versions {left!r} and {right!r}")
    return 0


@dataclass(frozen=True)
class Binary:
    asset: str
    suite: str
    package: str
    version: str
    architecture: str
    size: int
    sha256: str

    @property
    def identity(self):
        return self.suite, self.package, self.version, self.architecture

    @property
    def targets(self):
        architectures = ARCHITECTURES if self.architecture == "all" else (self.architecture,)
        return tuple(f"{self.suite}-{arch}" for arch in architectures)

    @property
    def filename(self):
        if re.fullmatch(r"[a-z0-9.-]+", self.package) and re.fullmatch(r"[A-Za-z0-9.-]+", self.version):
            plain = f"{self.package}_{self.version}_{self.architecture}.deb"
            if len(plain) <= 180 and ".." not in plain:
                return plain
        package = re.sub(r"[^a-z0-9-]+", ".", self.package)[:55]
        version = re.sub(r"[^A-Za-z0-9-]+", ".", self.version)[:55]
        token = sha256(f"{self.package}\0{self.version}".encode()).hexdigest()
        return f"{package}_{version}_{self.architecture}_{token}.deb"


def validate_manifest(data, *, source=None, tag=None, commit=None):
    if len(data) > MAX_MANIFEST_BYTES:
        raise Invalid("Manifest exceeds 1 MiB")
    raw = _validate_json(data, SCHEMA, "manifest")
    repository_name(raw["repository"])
    if type(raw["schema"]) is not int or not GIT_OBJECT_ID.fullmatch(raw["source_commit"]):
        raise Invalid("Invalid source commit")
    if ((source and raw["repository"] != source.url)
            or (tag is not None and raw["tag"] != tag)
            or (commit is not None and raw["source_commit"] != commit)):
        raise Invalid("Manifest origin, tag, or commit does not match its release")

    binaries = []
    seen_assets = set()
    coverage = defaultdict(dict)
    for row in raw["packages"]:
        binary = Binary(**row)
        if not (ASSET.fullmatch(binary.asset) and PACKAGE.fullmatch(binary.package)
                and HASH.fullmatch(binary.sha256) and type(binary.size) is int):
            raise Invalid(f"Invalid binary fields for {binary.asset!r}")
        if binary.asset.lower() in seen_assets or ".." in binary.asset:
            raise Invalid(f"Duplicate or ambiguous package asset {binary.asset!r}")
        seen_assets.add(binary.asset.lower())
        if binary.package.endswith("-dbgsym"):
            raise Invalid("Debug symbols are upstream release sidecars")
        check_version(binary.version)
        arches = coverage[binary.package, binary.suite]
        if binary.architecture in arches:
            raise Invalid(f"Repeated package/suite/architecture: {binary.identity!r}")
        arches[binary.architecture] = binary.version
        binaries.append(binary)

    packages = {binary.package for binary in binaries}
    if source and not source.packages <= packages:
        raise Invalid(f"Missing required packages: {sorted(source.packages - packages)}")
    for package in sorted(packages):
        for suite in SUITES:
            arches = coverage[package, suite]
            if set(arches) not in (set(ARCHITECTURES), {"all"}) or len(set(arches.values())) != 1:
                raise Invalid(f"Incomplete or mixed matrix for {package}/{suite}")
    return raw, tuple(binaries)


def file_digest(path):
    with path.open("rb") as stream:
        return digest(stream, "sha256").hexdigest()


def inspect_binary(binary, path):
    if path.stat().st_size != binary.size or file_digest(path) != binary.sha256:
        raise Invalid(f"Size or checksum mismatch for {binary.asset}")
    result = subprocess.run(
        ["dpkg-deb", "-W", "--showformat=${Package}\n${Version}\n${Architecture}\n", str(path.resolve())],
        capture_output=True, text=True, timeout=30, check=False,
    )
    expected = [binary.package, binary.version, binary.architecture]
    if result.returncode or result.stdout.splitlines() != expected:
        raise Invalid(f"Unexpected .deb control metadata in {binary.asset}: "
                      f"expected {expected!r}, got {result.stdout[:200]!r}")
