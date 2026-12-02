"""GitHub.com transport for release metadata and exact asset bytes."""

import base64
import hashlib
import http.client
import json
import re
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
API_VERSION = "2022-11-28"
MAX_RELEASE_ASSETS = 1_000
MAX_ASSET_BYTES = (2 << 30) - 1
MAX_API_BYTES = 16 << 20
CHUNK = 256 << 10
ASSET_HOSTS = {
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "github-production-release-asset-2e65be.s3.amazonaws.com",
}
APT_NAMES = {
    "Packages", "Packages.gz", "Packages.xz", "Release", "Release.gpg",
    "InRelease", "embarcos-archive-key.asc", "embarcos-archive-key.fingerprint",
    "apt-publication.json",
}
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
ASSET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,254}\Z")
GIT_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
NETWORK_ERRORS = (URLError, TimeoutError, ConnectionError, http.client.HTTPException)


class GitHubError(RuntimeError):
    def __init__(self, message, *, status=None, retryable=False, delay=0):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.delay = delay


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _repo_path(repo):
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo.split("/")[1] in {".", ".."}:
        raise GitHubError(f"Invalid GitHub repository name: {repo!r}")
    return f"/repos/{repo}"


def _positive_id(value, label):
    if type(value) is not int or value <= 0:
        raise GitHubError(f"GitHub returned an invalid {label} ID")
    return value


def _git_object_id(value):
    if not isinstance(value, str) or not GIT_OBJECT_ID.fullmatch(value):
        raise GitHubError("GitHub returned an invalid Git object ID")
    return value


def _ref_name(name):
    if (
        not isinstance(name, str) or not name or len(name) > 255
        or any(ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in name)
        or ".." in name or "@{" in name
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
    ):
        raise GitHubError("Invalid Git ref name")
    return quote(name, safe="/")


def _asset_size(asset):
    size = asset.get("size")
    if type(size) is not int or not 0 <= size <= MAX_ASSET_BYTES:
        raise GitHubError("GitHub returned an invalid asset size")
    return size


def _asset_digest(asset):
    digest = asset.get("digest")
    if digest is None:
        return None
    if not isinstance(digest, str) or not digest.startswith("sha256:") or not SHA256.fullmatch(digest[7:]):
        raise GitHubError("GitHub returned an invalid asset digest")
    return digest[7:]


def _as_object(value):
    if not isinstance(value, dict):
        raise GitHubError("GitHub returned a non-object response")
    return value


def _validate_download_host(url):
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc in ASSET_HOSTS and not parts.fragment:
            return
    except ValueError:
        pass
    raise GitHubError("GitHub redirected an asset outside the allowed release storage hosts")


def _read_stream(response, output, limit, deadline, *, digest=None):
    read = getattr(response, "read1", response.read)
    count = 0
    while True:
        if time.monotonic() >= deadline:
            raise GitHubError("GitHub response exceeded the transfer deadline", retryable=True)
        block = read(min(CHUNK, limit - count + 1))
        if not block:
            return count
        count += len(block)
        if count > limit:
            raise GitHubError("GitHub response exceeded the expected byte limit")
        output.write(block)
        if digest is not None:
            digest.update(block)


class GitHub:
    def __init__(self, token=None, *, timeout=30, attempts=4, transfer_timeout=900):
        self.token = token
        self.timeout = timeout
        self.attempts = attempts
        self.transfer_timeout = transfer_timeout
        self.opener = build_opener(_NoRedirect())

    def _open(self, url, *, method="GET", accept="application/vnd.github+json", data=None, headers=None):
        request_headers = {
            "Accept": accept,
            "Accept-Encoding": "identity",
            "User-Agent": "EmbarcOS-Debian-Mirror",
        }
        host = urlsplit(url).netloc
        if host in {"api.github.com", "uploads.github.com"}:
            request_headers["X-GitHub-Api-Version"] = API_VERSION
            if self.token:
                request_headers["Authorization"] = f"Bearer {self.token}"
        if headers:
            request_headers.update(headers)
        request = Request(url, data=data, method=method, headers=request_headers)
        return self.opener.open(request, timeout=self.timeout)

    @staticmethod
    def _http_error(exc, operation):
        status = exc.code
        request_id = exc.headers.get("X-GitHub-Request-Id")
        remaining = exc.headers.get("X-RateLimit-Remaining")
        reset = exc.headers.get("X-RateLimit-Reset")
        retry_after = exc.headers.get("Retry-After")
        error_detail = ""
        with exc:
            try:
                body = json.loads(exc.read(8192))
            except (ValueError, OSError, http.client.HTTPException):
                body = {}
        if isinstance(body, dict) and isinstance(body.get("message"), str):
            # Strip control characters and keep diagnostics on one terminal line.
            error_detail = " ".join(body["message"].split())[:200]
        rate_limited = status == 429 or (
            status == 403 and (remaining == "0" or retry_after or "rate limit" in error_detail.lower())
        )
        delay = int(retry_after) if retry_after and retry_after.isdecimal() else 0
        if rate_limited and remaining == "0" and reset and reset.isdecimal():
            delay = max(delay, int(reset) - int(time.time()) + 1)
        if rate_limited and delay == 0:
            delay = 60
        message = f"{operation}: GitHub HTTP {status}"
        if error_detail:
            message += f" ({error_detail!r})"
        if request_id:
            message += f" [request {request_id}]"
        if rate_limited:
            message += f"; rate limited, retry in about {delay}s"
        if status in {401, 403} and not rate_limited:
            message += "; check token permissions and repository access"
        return GitHubError(
            message, status=status, retryable=status in TRANSIENT_STATUS or rate_limited, delay=delay,
        )

    @staticmethod
    def _wait(error, attempt):
        if error.delay > 60:
            raise error
        time.sleep(max(error.delay, 2 ** attempt))

    def _json_once(self, path, *, method="GET", body=None):
        operation = f"{method} {path.split('?')[0]}"
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else None
        deadline = time.monotonic() + self.transfer_timeout
        try:
            with self._open(API + path, method=method, data=data, headers=headers) as response:
                if response.status == 204:
                    return None
                with tempfile.SpooledTemporaryFile(max_size=1 << 20) as buffer:
                    _read_stream(response, buffer, MAX_API_BYTES, deadline)
                    buffer.seek(0)
                    return json.load(buffer)
        except HTTPError as exc:
            raise self._http_error(exc, operation) from None
        except NETWORK_ERRORS:
            raise GitHubError(f"{operation}: GitHub connection interrupted", retryable=True) from None
        except ValueError:
            raise GitHubError(f"{operation}: GitHub returned invalid JSON") from None

    def _json(self, path, *, method="GET", body=None):
        attempts = self.attempts if method == "GET" else 1
        for attempt in range(attempts):
            try:
                return self._json_once(path, method=method, body=body)
            except GitHubError as error:
                if not error.retryable or attempt + 1 == attempts:
                    raise
                self._wait(error, attempt)

    def _pages(self, path):
        # Request the documented maximum page size explicitly. Stop on the
        # short page, or fail if the API keeps repeating an object.
        seen = set()
        for page in range(1, 1001):
            rows = self._json(f"{path}?per_page=100&page={page}")
            if not isinstance(rows, list) or len(rows) > 100:
                raise GitHubError(f"GitHub returned an invalid page for {path}")
            for row in rows:
                row_id = _positive_id(_as_object(row).get("id"), "object")
                if row_id in seen:
                    raise GitHubError(f"GitHub changed {path} during pagination; retry synchronization")
                seen.add(row_id)
                yield row
            if len(rows) < 100:
                return
        raise GitHubError(f"GitHub pagination limit exceeded for {path}")

    def repository(self, repo):
        row = _as_object(self._json(_repo_path(repo)))
        _positive_id(row.get("id"), "repository")
        if str(row.get("full_name", "")).lower() != repo.lower():
            raise GitHubError(f"GitHub returned a different repository for {repo}")
        return row

    def releases(self, repo):
        return list(self._pages(f"{_repo_path(repo)}/releases"))

    def assets(self, repo, release_id):
        assets = {}
        release_id = _positive_id(release_id, "release")
        for row in self._pages(f"{_repo_path(repo)}/releases/{release_id}/assets"):
            name = row.get("name")
            if not isinstance(name, str) or name in assets:
                raise GitHubError(f"Invalid or duplicate asset name in release {release_id}")
            assets[name] = row
        return assets

    def default_head(self, repo, branch):
        ref = _as_object(self._json(f"{_repo_path(repo)}/git/ref/heads/{_ref_name(branch)}"))
        if ref.get("ref") != f"refs/heads/{branch}":
            raise GitHubError(f"GitHub returned a different branch for {repo}")
        obj = _as_object(ref.get("object"))
        if obj.get("type") != "commit":
            raise GitHubError(f"GitHub branch {repo}/{branch} is not a commit")
        return _git_object_id(obj.get("sha"))

    def root_file(self, repo, commit, name, *, max_bytes):
        route = _repo_path(repo)
        tree = _as_object(self._json(f"{route}/git/trees/{_git_object_id(commit)}"))
        entries = tree.get("tree")
        if not isinstance(entries, list) or tree.get("truncated") is not False:
            raise GitHubError(f"GitHub did not return a complete root tree for {repo}@{commit}")
        matching = [entry for row in entries if (entry := _as_object(row)).get("path") == name]
        if not matching:
            return None
        entry = matching[0]
        size = entry.get("size")
        if (len(matching) != 1 or entry.get("type") != "blob" or entry.get("mode") not in {"100644", "100755"}
                or type(size) is not int or not 0 <= size <= max_bytes):
            raise GitHubError(f"Expected a regular file up to {max_bytes} bytes for {repo}@{commit}:{name}")
        sha = _git_object_id(entry.get("sha"))
        blob = _as_object(self._json(f"{route}/git/blobs/{sha}"))
        content = blob.get("content")
        if (blob.get("sha") != sha or blob.get("size") != size or blob.get("encoding") != "base64"
                or not isinstance(content, str)):
            raise GitHubError(f"GitHub returned invalid file data for {repo}@{commit}:{name}")
        try:
            data = base64.b64decode(content.replace("\n", ""), validate=True)
        except ValueError:
            raise GitHubError(f"GitHub returned invalid base64 for {repo}@{commit}:{name}") from None
        if len(data) != size:
            raise GitHubError(f"GitHub returned a different file size for {repo}@{commit}:{name}")
        return data

    def tag_commit(self, repo, tag):
        route = _repo_path(repo)
        ref = _as_object(self._json(f"{route}/git/ref/tags/{_ref_name(tag)}"))
        if ref.get("ref") != f"refs/tags/{tag}":
            raise GitHubError(f"GitHub returned a different tag for {repo}")
        obj = _as_object(ref.get("object"))
        seen = set()
        for _ in range(8):
            sha = _git_object_id(obj.get("sha"))
            if obj.get("type") == "commit":
                return sha
            if obj.get("type") != "tag" or sha in seen:
                break
            seen.add(sha)
            tagged = _as_object(self._json(f"{route}/git/tags/{sha}"))
            if tagged.get("sha") != sha:
                raise GitHubError(f"GitHub returned a different annotated tag for {repo}")
            obj = _as_object(tagged.get("object"))
        raise GitHubError(f"GitHub tag {repo}/{tag} does not resolve to a commit")

    def find_release(self, repo, tag):
        try:
            row = _as_object(self._json(f"{_repo_path(repo)}/releases/tags/{_ref_name(tag)}"))
        except GitHubError as error:
            if error.status != 404:
                raise
            # The tag endpoint only resolves published releases.
            matching = [row for row in self.releases(repo) if row.get("tag_name") == tag]
            if len(matching) > 1:
                raise GitHubError(f"Multiple releases share {repo}/{tag}")
            return matching[0] if matching else None
        if row.get("tag_name") != tag:
            raise GitHubError(f"GitHub returned a different release for {repo}/{tag}")
        _positive_id(row.get("id"), "release")
        return row

    @staticmethod
    def writable_release(row, repo, tag):
        _positive_id(row.get("id"), "release")
        if row.get("tag_name") != tag:
            raise GitHubError(f"GitHub returned a different release for {repo}/{tag}")
        if row.get("immutable") is True:
            raise GitHubError(
                f"{repo}/{tag} is a GitHub-immutable release; persistent mirror collections "
                "require GitHub release immutability disabled before collection creation"
            )
        if row.get("draft") is not False or row.get("prerelease") is not False or not row.get("published_at"):
            raise GitHubError(f"{repo}/{tag} is not a published stable mirror collection")
        return row

    def ensure_release(self, repo, tag, target_commitish):
        if not self.token:
            raise GitHubError("A GitHub token is required to create or manage mirror releases")
        existing = self.find_release(repo, tag)
        if existing is not None:
            return self.writable_release(existing, repo, tag)
        body = {
            "tag_name": tag,
            "target_commitish": target_commitish,
            "name": tag,
            "body": (
                f"EmbarcOS supplemental packages for Debian {tag}. "
                "This flat APT repository contains amd64, arm64, armhf, and architecture-independent packages. "
                f"See [APT setup](https://github.com/{repo}/blob/{target_commitish}/docs/apt.md)."
            ),
            "draft": False,
            "prerelease": False,
            "make_latest": "false",
        }
        for attempt in range(self.attempts):
            try:
                row = _as_object(self._json(f"{_repo_path(repo)}/releases", method="POST", body=body))
            except GitHubError as error:
                if not error.retryable and error.status != 422:
                    raise
                row = self.find_release(repo, tag)
                if row is None:
                    if not error.retryable or attempt + 1 == self.attempts:
                        raise
                    self._wait(error, attempt)
                    continue
            return self.writable_release(row, repo, tag)
        raise AssertionError("release attempts exhausted")

    def _asset_response(self, repo, asset_id):
        url = f"{API}{_repo_path(repo)}/releases/assets/{asset_id}"
        for _ in range(5):
            try:
                return self._open(url, accept="application/octet-stream")
            except HTTPError as exc:
                if exc.code not in {301, 302, 303, 307, 308}:
                    raise self._http_error(exc, f"Download {repo} asset {asset_id}") from None
                with exc:
                    location = exc.headers.get("Location", "")
                _validate_download_host(location)
                url = location
        raise GitHubError(f"Too many redirects for {repo} asset {asset_id}")

    def download(self, repo, asset, path, *, max_bytes, sha256=None):
        asset_id = _positive_id(asset.get("id"), "asset")
        size = _asset_size(asset)
        if type(max_bytes) is not int or max_bytes < 0:
            raise GitHubError("Invalid download byte limit")
        if asset.get("state") != "uploaded" or size > max_bytes:
            raise GitHubError(f"{repo} asset {asset_id} is not uploaded or exceeds the configured limit")
        remote_digest = _asset_digest(asset)
        if sha256 is not None and (not isinstance(sha256, str) or not SHA256.fullmatch(sha256)):
            raise GitHubError("Invalid expected SHA-256")
        if sha256 and remote_digest and remote_digest != sha256:
            raise GitHubError(f"{repo} asset {asset_id} GitHub digest differs from expected SHA-256")
        expected = sha256 or remote_digest
        path = Path(path)
        for attempt in range(self.attempts):
            temp = None
            try:
                deadline = time.monotonic() + self.transfer_timeout
                digest = hashlib.sha256()
                with self._asset_response(repo, asset_id) as response:
                    length = response.headers.get("Content-Length")
                    if length is not None and (not length.isdecimal() or int(length) != size):
                        raise GitHubError(f"{repo} asset {asset_id} Content-Length differs from the asset size")
                    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".download-", delete=False) as output:
                        temp = Path(output.name)
                        count = _read_stream(response, output, size, deadline, digest=digest)
                if count != size:
                    raise GitHubError(f"{repo} asset {asset_id} is truncated", retryable=True)
                actual = digest.hexdigest()
                if expected is not None and actual != expected:
                    raise GitHubError(f"{repo} asset {asset_id} downloaded SHA-256 differs from expected SHA-256")
                temp.replace(path)
                return actual
            except NETWORK_ERRORS:
                error = GitHubError(f"Download {repo} asset {asset_id}: connection interrupted", retryable=True)
            except GitHubError as exc:
                error = exc
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            if not error.retryable or attempt + 1 == self.attempts:
                raise error
            self._wait(error, attempt)
        raise AssertionError("download attempts exhausted")

    def asset_matches(self, repo, asset, *, size, sha256):
        """Return whether a GitHub asset contains the expected bytes."""
        _positive_id(asset.get("id"), "asset")
        if asset.get("state") != "uploaded" or _asset_size(asset) != size:
            return False
        digest = _asset_digest(asset)
        if digest is None:
            with tempfile.TemporaryDirectory() as directory:
                digest = self.download(repo, asset, Path(directory) / "verify", max_bytes=size)
        return digest == sha256

    def _upload(self, repo, release_id, path, name, size):
        url = f"{UPLOADS}{_repo_path(repo)}/releases/{release_id}/assets?{urlencode({'name': name})}"
        deadline = time.monotonic() + self.transfer_timeout
        operation = f"Upload {name!r} to {repo} release {release_id}"
        try:
            with path.open("rb") as source:
                headers = {"Content-Type": "application/octet-stream", "Content-Length": str(size)}
                with self._open(url, method="POST", data=source, headers=headers) as response:
                    with tempfile.SpooledTemporaryFile(max_size=1 << 20) as buffer:
                        _read_stream(response, buffer, MAX_API_BYTES, deadline)
                        buffer.seek(0)
                        row = _as_object(json.load(buffer))
        except HTTPError as exc:
            raise self._http_error(exc, operation) from None
        except NETWORK_ERRORS:
            raise GitHubError(f"{operation}: connection interrupted", retryable=True) from None
        except ValueError:
            raise GitHubError(f"{operation}: GitHub returned invalid JSON", retryable=True) from None
        if row.get("name") != name:
            raise GitHubError(f"{operation}: GitHub returned an unexpected uploaded filename")
        return row

    def _delete(self, repo, asset_id, *, only_starter=False):
        route = f"{_repo_path(repo)}/releases/assets/{_positive_id(asset_id, 'asset')}"
        for attempt in range(self.attempts):
            try:
                if only_starter:
                    row = _as_object(self._json(route))
                    if row.get("id") != asset_id or row.get("state") != "starter" or _asset_size(row) != 0:
                        raise GitHubError(f"{repo} asset {asset_id} changed before starter cleanup")
                self._json(route, method="DELETE")
                return
            except GitHubError as error:
                if error.status == 404:
                    return
                if not error.retryable or attempt + 1 == self.attempts:
                    raise
                self._wait(error, attempt)

    def _ensure_asset(self, repo, release_id, path, name, *, digest=None, replace=False):
        if not self.token:
            raise GitHubError("A GitHub token is required to upload release assets")
        if not isinstance(name, str) or not ASSET_NAME.fullmatch(name) or name.endswith("."):
            raise GitHubError("Unsafe destination asset name")
        release_id = _positive_id(release_id, "release")
        path = Path(path)
        size = path.stat().st_size
        if size > MAX_ASSET_BYTES:
            raise GitHubError(f"{name!r} exceeds GitHub's per-asset size limit")
        with path.open("rb") as source:
            actual = hashlib.file_digest(source, "sha256").hexdigest()
        if digest is not None and actual != digest:
            raise GitHubError(f"Local file for {name!r} changed after verification")
        for attempt in range(self.attempts):
            assets = self.assets(repo, release_id)
            row = assets.get(name)
            if row is not None:
                if self.asset_matches(repo, row, size=size, sha256=actual):
                    return row
                if row.get("state") == "starter" and _asset_size(row) == 0:
                    self._delete(repo, row["id"], only_starter=True)
                elif replace and row.get("state") == "uploaded":
                    self._delete(repo, row["id"])
                else:
                    raise GitHubError(f"{repo} release {release_id} asset {name!r} conflicts with verified bytes")
            elif len(assets) >= MAX_RELEASE_ASSETS:
                raise GitHubError(f"{repo} release {release_id} has reached GitHub's asset limit")
            try:
                uploaded = self._upload(repo, release_id, path, name, size)
            except GitHubError as error:
                if not error.retryable and error.status != 422:
                    raise
                # The server may have committed an upload before returning
                # 502, a connection error, or an already-exists response.
                after = self.assets(repo, release_id).get(name)
                if after is not None and self.asset_matches(repo, after, size=size, sha256=actual):
                    return after
                if after is not None and after.get("state") != "starter":
                    raise GitHubError(f"{repo} release {release_id} asset {name!r} changed during upload") from None
                if not error.retryable or attempt + 1 == self.attempts:
                    raise
                self._wait(error, attempt)
                continue
            if not self.asset_matches(repo, uploaded, size=size, sha256=actual):
                raise GitHubError(f"GitHub upload of {name!r} did not verify")
            return uploaded
        raise AssertionError("upload attempts exhausted")

    def ensure_asset(self, repo, release_id, path, *, name, sha256=None):
        return self._ensure_asset(repo, release_id, path, name, digest=sha256)

    def replace_asset(self, repo, release_id, path, *, name):
        if name not in APT_NAMES:
            raise GitHubError("Only generated APT metadata may be replaced")
        return self._ensure_asset(repo, release_id, path, name, replace=True)
