import base64
import hashlib
import io
import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from mirror.github import API, MAX_RELEASE_ASSETS, GitHub, GitHubError

REPO = "test/project"
RELEASE = 12
TAG = "trixie-amd64"
NAME = "example_1.0+deb13_amd64.deb"
PAYLOAD = b"!<arch>\ncompleted Debian build"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


class Response(io.BytesIO):
    def __init__(self, body, headers=None, status=200):
        super().__init__(body)
        self.headers = headers or {}
        self.status = status


def asset(name=NAME, *, body=PAYLOAD, state="uploaded", digest=True, asset_id=8):
    return {
        "id": asset_id,
        "name": name,
        "state": state,
        "size": len(body),
        "digest": f"sha256:{hashlib.sha256(body).hexdigest()}" if digest else None,
    }


def http_error(status, *, headers=None, message="error"):
    response_headers = Message()
    for key, value in (headers or {}).items():
        response_headers[key] = value
    return HTTPError(API, status, "", response_headers, io.BytesIO(json.dumps({"message": message}).encode()))


class GitHubTransportTest(unittest.TestCase):
    def setUp(self):
        self.github = GitHub("fake-authenticator", attempts=2)
        self.github.opener = Mock()
        sleeper = patch("mirror.github.time.sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "download"

    def test_secure_release_redirect_and_exact_bytes(self):
        self.github.opener.open.side_effect = [
            http_error(302, headers={"Location": "https://release-assets.githubusercontent.com/storage/file?sig=signed"}),
            Response(PAYLOAD, {"Content-Length": str(len(PAYLOAD))}),
        ]
        self.assertEqual(self.github.download(REPO, asset(), self.path, max_bytes=4096, sha256=DIGEST), DIGEST)
        self.assertEqual(self.path.read_bytes(), PAYLOAD)
        first, second = [call.args[0] for call in self.github.opener.open.call_args_list]
        self.assertEqual(first.full_url, f"{API}/repos/{REPO}/releases/assets/8")
        self.assertEqual(first.get_header("Authorization"), "Bearer fake-authenticator")
        self.assertEqual(first.get_header("Accept"), "application/octet-stream")
        self.assertIsNone(second.get_header("Authorization"))

    def test_unrelated_redirect_rejected(self):
        for url in (
            "https://release-assets.githubusercontent.com.example.org/file",
            "https://release-assets.githubusercontent.com@api.github.com/private",
            "http://release-assets.githubusercontent.com/file",
            "https://github.com/test/private",
        ):
            with self.subTest(url=url):
                self.github.opener.open.reset_mock()
                self.github.opener.open.side_effect = [http_error(302, headers={"Location": url})]
                with self.assertRaisesRegex(GitHubError, "outside the allowed"):
                    self.github.download(REPO, asset(), self.path, max_bytes=4096)
                self.github.opener.open.assert_called_once()
                self.assertFalse(self.path.exists())

    def test_repository_rename_redirect_not_followed(self):
        self.github.opener.open.side_effect = [http_error(301, headers={"Location": f"{API}/repos/test/other"})]
        with self.assertRaisesRegex(GitHubError, "HTTP 301"):
            self.github.repository(REPO)
        self.github.opener.open.assert_called_once()

    def test_download_rejects_conflicting_api_digest_before_network(self):
        with self.assertRaisesRegex(GitHubError, "GitHub digest differs"):
            self.github.download(REPO, asset(body=b"wrong"), self.path, max_bytes=4096, sha256=DIGEST)
        self.github.opener.open.assert_not_called()

    def test_corrupt_equal_size_download_rejected_and_cleaned(self):
        corrupt = bytes(len(PAYLOAD))
        self.github.opener.open.return_value = Response(corrupt)
        with self.assertRaisesRegex(GitHubError, "downloaded SHA-256 differs"):
            self.github.download(REPO, asset(), self.path, max_bytes=4096, sha256=DIGEST)
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_download_size_limit_and_preservation_of_existing_path(self):
        self.path.write_text("old")
        self.github.opener.open.return_value = Response(PAYLOAD + b"extra")
        with self.assertRaisesRegex(GitHubError, "expected byte limit"):
            self.github.download(REPO, asset(), self.path, max_bytes=4096)
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_retry_truncated_download(self):
        self.github.opener.open.side_effect = [Response(PAYLOAD[:-1]), Response(PAYLOAD)]
        self.assertEqual(self.github.download(REPO, asset(), self.path, max_bytes=4096), DIGEST)
        self.sleep.assert_called_once_with(1)

    def test_rate_limits_and_permission_errors_are_distinct(self):
        result = {"id": 123, "full_name": REPO}
        self.github.opener.open.side_effect = [
            http_error(403, headers={"Retry-After": "7"}, message="You have exceeded a secondary rate limit"),
            Response(json.dumps(result).encode()),
        ]
        self.assertEqual(self.github.repository(REPO), result)
        self.sleep.assert_called_once_with(7)
        self.github.opener.open.side_effect = [http_error(403, message="Resource not accessible by integration")]
        with self.assertRaisesRegex(GitHubError, "check token permissions"):
            self.github.repository(REPO)

    def test_release_and_asset_pagination(self):
        self.github._json = Mock(side_effect=[
            [{"id": n} for n in range(1, 101)],
            [{"id": 101}],
            [{"id": n, "name": f"{n}.deb"} for n in range(1, 101)],
            [{"id": 101, "name": "101.deb"}],
        ])
        self.assertEqual(len(self.github.releases(REPO)), 101)
        assets = self.github.assets(REPO, RELEASE)
        self.assertEqual(len(assets), 101)
        self.assertEqual(assets["101.deb"]["id"], 101)
        self.assertEqual(
            [call.args[0] for call in self.github._json.call_args_list],
            [
                f"/repos/{REPO}/releases?per_page=100&page=1",
                f"/repos/{REPO}/releases?per_page=100&page=2",
                f"/repos/{REPO}/releases/{RELEASE}/assets?per_page=100&page=1",
                f"/repos/{REPO}/releases/{RELEASE}/assets?per_page=100&page=2",
            ],
        )

    def test_moving_pages_fail_when_api_repeats_ids(self):
        self.github._json = Mock(return_value=[{"id": n} for n in range(1, 101)])
        with self.assertRaisesRegex(GitHubError, "changed .* during pagination"):
            self.github.releases(REPO)

    def test_annotated_tag_peels_to_commit(self):
        tag, commit = "a" * 40, "b" * 40
        self.github._json = Mock(side_effect=[
            {"ref": "refs/tags/version/one", "object": {"type": "tag", "sha": tag}},
            {"sha": tag, "object": {"type": "commit", "sha": commit}},
        ])
        self.assertEqual(self.github.tag_commit(REPO, "version/one"), commit)
        self.assertEqual(
            [call.args[0] for call in self.github._json.call_args_list],
            [f"/repos/{REPO}/git/ref/tags/version/one", f"/repos/{REPO}/git/tags/{tag}"],
        )

    def test_sha256_default_branch_and_tag_refs(self):
        commit = "b" * 64
        self.github._json = Mock(side_effect=[
            {"ref": "refs/heads/main", "object": {"type": "commit", "sha": commit}},
            {"ref": "refs/tags/v1", "object": {"type": "commit", "sha": commit}},
            {"ref": "refs/heads/main", "object": {"type": "commit", "sha": commit[:-1]}},
        ])
        self.assertEqual(self.github.default_head(REPO, "main"), commit)
        self.assertEqual(self.github.tag_commit(REPO, "v1"), commit)
        with self.assertRaisesRegex(GitHubError, "invalid Git object ID"):
            self.github.default_head(REPO, "main")

    def test_root_file_is_read_from_a_pinned_commit(self):
        path, commit, blob = "embarcos-pkg.json", "b" * 64, "c" * 64
        data = b'{"schema": 1}\n'
        entry = {"path": path, "mode": "100644", "type": "blob", "size": len(data), "sha": blob}
        self.github._json = Mock(side_effect=[
            {"tree": [entry], "truncated": False},
            {"sha": blob, "size": len(data), "encoding": "base64", "content": base64.encodebytes(data).decode()},
            {"tree": [], "truncated": False},
        ])
        self.assertEqual(self.github.root_file(REPO, commit, path, max_bytes=1024), data)
        self.assertIsNone(self.github.root_file(REPO, commit, path, max_bytes=1024))
        self.assertEqual([call.args[0] for call in self.github._json.call_args_list], [
            f"/repos/{REPO}/git/trees/{commit}", f"/repos/{REPO}/git/blobs/{blob}",
            f"/repos/{REPO}/git/trees/{commit}",
        ])
        for entry_changes in ({"mode": "120000"}, {"size": 1025}):
            self.github._json = Mock(return_value={"tree": [{**entry, **entry_changes}], "truncated": False})
            with self.subTest(entry_changes=entry_changes), self.assertRaisesRegex(GitHubError, "regular file"):
                self.github.root_file(REPO, commit, path, max_bytes=1024)
            self.github._json.assert_called_once()

    def test_ref_and_repo_traversal_are_rejected(self):
        for repo, tag in (("test/..", "v1"), (REPO, "../heads/main"), (REPO, "a?b"), (REPO, "first/.hidden")):
            with self.subTest(repo=repo, tag=tag), self.assertRaises(GitHubError):
                self.github.tag_commit(repo, tag)
        self.github.opener.open.assert_not_called()

    def test_existing_target_release_and_immutable_detection(self):
        row = {"id": RELEASE, "tag_name": TAG, "draft": False, "prerelease": False, "published_at": "date"}
        self.github.find_release = Mock(return_value=row)
        self.assertEqual(self.github.ensure_release(REPO, TAG, "main"), row)
        row["immutable"] = True
        with self.assertRaisesRegex(GitHubError, "GitHub-immutable"):
            self.github.ensure_release(REPO, TAG, "main")
        self.github.opener.open.assert_not_called()

    def test_ambiguous_release_create_reconciles_before_retry(self):
        row = {"id": RELEASE, "tag_name": TAG, "draft": False, "prerelease": False, "published_at": "date"}
        self.github.find_release = Mock(side_effect=[None, row])
        self.github._json = Mock(side_effect=GitHubError("timeout", retryable=True))
        self.assertEqual(self.github.ensure_release(REPO, TAG, "main"), row)
        self.github._json.assert_called_once()

    def test_existing_exact_asset_is_noop_with_content_fallback(self):
        self.path.write_bytes(PAYLOAD)
        existing = asset(digest=False)
        self.github.assets = Mock(return_value={NAME: existing})
        self.github.opener.open.return_value = Response(PAYLOAD)
        self.assertEqual(self.github.ensure_asset(REPO, RELEASE, self.path, name=NAME), existing)
        self.github.opener.open.assert_called_once()
        self.assertEqual(self.github.opener.open.call_args.args[0].get_method(), "GET")

    def test_failed_upload_that_committed_is_reconciled(self):
        self.path.write_bytes(PAYLOAD)
        existing = asset()
        self.github.assets = Mock(side_effect=[{}, {NAME: existing}])
        self.github._upload = Mock(side_effect=GitHubError("502", status=502, retryable=True))
        self.assertEqual(self.github.ensure_asset(REPO, RELEASE, self.path, name=NAME), existing)
        self.github._upload.assert_called_once()

    def test_empty_starter_recovered_on_retry(self):
        self.path.write_bytes(PAYLOAD)
        starter = asset(body=b"", state="starter", digest=False)
        existing = asset()
        self.github.assets = Mock(side_effect=[{}, {NAME: starter}, {NAME: starter}])
        self.github._upload = Mock(side_effect=[GitHubError("502", status=502, retryable=True), existing])
        self.github._json = Mock(side_effect=[starter, None])
        self.assertEqual(self.github.ensure_asset(REPO, RELEASE, self.path, name=NAME), existing)
        self.assertEqual(self.github._upload.call_count, 2)
        self.assertEqual(self.github._json.call_args.kwargs, {"method": "DELETE"})

    def test_conflict_never_deletes_or_uploads(self):
        self.path.write_bytes(PAYLOAD)
        self.github.assets = Mock(return_value={NAME: asset(body=b"existing")})
        with self.assertRaisesRegex(GitHubError, "conflicts with verified bytes"):
            self.github.ensure_asset(REPO, RELEASE, self.path, name=NAME)
        self.github.opener.open.assert_not_called()

    def test_capacity_fails_before_upload(self):
        self.path.write_bytes(PAYLOAD)
        self.github.assets = Mock(return_value={f"{n}.deb": {} for n in range(MAX_RELEASE_ASSETS)})
        with self.assertRaisesRegex(GitHubError, "reached GitHub's asset limit"):
            self.github.ensure_asset(REPO, RELEASE, self.path, name=NAME)
        self.github.opener.open.assert_not_called()

    def test_mutable_metadata_updates_only_whitelisted_names(self):
        self.path.write_bytes(PAYLOAD)
        with self.assertRaisesRegex(GitHubError, "Only generated APT metadata"):
            self.github.replace_asset(REPO, RELEASE, self.path, name=NAME)
        old = asset(name="InRelease", body=PAYLOAD[:-1], asset_id=8)
        new = asset(name="InRelease", asset_id=9)
        self.github.assets = Mock(return_value={"InRelease": old})
        self.github._delete = Mock()
        self.github._upload = Mock(return_value=new)
        self.assertEqual(self.github.replace_asset(REPO, RELEASE, self.path, name="InRelease"), new)
        self.github._delete.assert_called_once_with(REPO, 8)
        self.github._upload.assert_called_once_with(REPO, RELEASE, self.path, "InRelease", len(PAYLOAD))


if __name__ == "__main__":
    unittest.main()
