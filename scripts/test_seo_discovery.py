#!/usr/bin/env python3
"""Offline unit tests for scripts/seo_discovery.py using temp git repos and mocked HTTP."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import seo_discovery as sd  # noqa: E402

TEST_TODAY = date(2026, 12, 28)
KEY = sd.INDEXNOW_KEY
KEY_FILE = sd.INDEXNOW_KEY_FILENAME
HOST = sd.SITE_HOST
ORIGIN = sd.SITE_ORIGIN


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write(repo: Path, rel_path: str, content: str | bytes) -> Path:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _make_sitemap_xml(
    items: list[tuple[str, str | None]],
    namespace: str = sd.SITEMAP_NS,
) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<urlset xmlns="{namespace}">',
    ]
    for loc, lastmod in items:
        lines.append("  <url>")
        lines.append(f"    <loc>{loc}</loc>")
        if lastmod is not None:
            lines.append(f"    <lastmod>{lastmod}</lastmod>")
        lines.append("  </url>")
    lines.append("</urlset>\n")
    return "\n".join(lines)


def _init_fixture_repo(repo: Path) -> str:
    _git(repo, "init")
    _git(repo, "config", "user.name", "SEO Test")
    _git(repo, "config", "user.email", "seo-test@example.invalid")

    _write(repo, "index.html", "<!doctype html><html><body>home v1</body></html>\n")
    _write(repo, "support.html", "<!doctype html><html><body>support v1</body></html>\n")
    _write(repo, "legal/privacy.html", "<!doctype html><html><body>privacy v1</body></html>\n")
    _write(repo, "docs/index.html", "<!doctype html><html><body>docs v1</body></html>\n")
    _write(repo, "js/main.js", "console.log('v1');\n")
    _write(repo, KEY_FILE, f"{KEY}\n")

    items = [
        (f"{ORIGIN}/", "2026-12-26"),
        (f"{ORIGIN}/support.html", "2026-12-28"),
        (f"{ORIGIN}/legal/privacy.html", None),
        (f"{ORIGIN}/docs/", None),
    ]
    _write(repo, "sitemap.xml", _make_sitemap_xml(items))
    _write(repo, "sitemap.txt", "\n".join(url for url, _ in items) + "\n")
    _write(
        repo,
        "robots.txt",
        f"User-agent: *\nAllow: /\nSitemap: {ORIGIN}/sitemap.xml\nSitemap: {ORIGIN}/sitemap.txt\n",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial fixture")
    return _git(repo, "rev-parse", "HEAD")


class TestSeoDiscoveryCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self.initial_sha = _init_fixture_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_fixture_passes_check(self) -> None:
        result = sd.run_check(self.repo, today=TEST_TODAY)
        self.assertEqual(
            [e.loc for e in result.entries],
            [
                f"{ORIGIN}/",
                f"{ORIGIN}/support.html",
                f"{ORIGIN}/legal/privacy.html",
                f"{ORIGIN}/docs/",
            ],
        )
        self.assertEqual(result.entries[0].rel_path, "index.html")
        self.assertEqual(result.entries[3].rel_path, "docs/index.html")
        self.assertEqual(result.key_filename, KEY_FILE)

    def test_xml_txt_mismatch_and_order_fail(self) -> None:
        _write(
            self.repo,
            "sitemap.txt",
            "\n".join(
                [
                    f"{ORIGIN}/support.html",
                    f"{ORIGIN}/",
                    f"{ORIGIN}/legal/privacy.html",
                    f"{ORIGIN}/docs/",
                ]
            )
            + "\n",
        )
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "order"):
            sd.run_check(self.repo, today=TEST_TODAY)

    def test_duplicate_url_in_xml_fails(self) -> None:
        items = [
            (f"{ORIGIN}/", "2026-12-26"),
            (f"{ORIGIN}/", "2026-12-26"),
        ]
        _write(self.repo, "sitemap.xml", _make_sitemap_xml(items))
        _write(self.repo, "sitemap.txt", f"{ORIGIN}/\n{ORIGIN}/\n")
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "Duplicate"):
            sd.run_check(self.repo, today=TEST_TODAY)

    def test_invalid_xml_namespace_fails(self) -> None:
        items = [(f"{ORIGIN}/", "2026-12-26")]
        _write(
            self.repo,
            "sitemap.xml",
            _make_sitemap_xml(items, namespace="http://example.com/wrong"),
        )
        _write(self.repo, "sitemap.txt", f"{ORIGIN}/\n")
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "urlset"):
            sd.run_check(self.repo, today=TEST_TODAY)

    def test_invalid_and_future_lastmod_fail(self) -> None:
        items = [(f"{ORIGIN}/", "2026-02-30")]
        _write(self.repo, "sitemap.xml", _make_sitemap_xml(items))
        _write(self.repo, "sitemap.txt", f"{ORIGIN}/\n")
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "calendar"):
            sd.run_check(self.repo, today=TEST_TODAY)

        future = (TEST_TODAY + timedelta(days=1)).isoformat()
        _write(self.repo, "sitemap.xml", _make_sitemap_xml([(f"{ORIGIN}/", future)]))
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "Future"):
            sd.run_check(self.repo, today=TEST_TODAY)

    def test_foreign_host_http_query_and_fragment_fail(self) -> None:
        bad_urls = [
            ("https://example.com/", "host"),
            (f"http://{HOST}/", "HTTPS"),
            (f"{ORIGIN}/?ref=1", "query"),
            (f"{ORIGIN}/?", "query"),
            (f"{ORIGIN}/#top", "fragment"),
            (f"{ORIGIN}/#", "fragment"),
        ]
        for bad_url, expected_pattern in bad_urls:
            with self.subTest(url=bad_url):
                _write(self.repo, "sitemap.xml", _make_sitemap_xml([(bad_url, None)]))
                _write(self.repo, "sitemap.txt", f"{bad_url}\n")
                with self.assertRaisesRegex(sd.SeoDiscoveryError, expected_pattern):
                    sd.run_check(self.repo, today=TEST_TODAY)

    def test_missing_local_target_fails(self) -> None:
        missing_url = f"{ORIGIN}/missing.html"
        _write(self.repo, "sitemap.xml", _make_sitemap_xml([(missing_url, None)]))
        _write(self.repo, "sitemap.txt", f"{missing_url}\n")
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "no local file"):
            sd.run_check(self.repo, today=TEST_TODAY)

    def test_robots_missing_sitemap_txt_fails(self) -> None:
        _write(
            self.repo,
            "robots.txt",
            f"User-agent: *\nAllow: /\nSitemap: {ORIGIN}/sitemap.xml\n",
        )
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "sitemap.txt"):
            sd.run_check(self.repo, today=TEST_TODAY)

    def test_invalid_key_content_fails(self) -> None:
        _write(self.repo, KEY_FILE, "wrong-key-value\n")
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "content"):
            sd.run_check(self.repo, today=TEST_TODAY)


class TestSeoDiscoveryPlanAndSubmit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self.before_sha = _init_fixture_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _forbid_get(self, url: str, headers: dict[str, str]) -> sd.HttpResponse:
        raise AssertionError(f"Unexpected HTTP GET to {url}")

    def _forbid_post(
        self, url: str, payload: dict[str, object], headers: dict[str, str]
    ) -> sd.HttpResponse:
        raise AssertionError(f"Unexpected HTTP POST to {url}")

    def test_plan_filters_changes_and_dry_run_makes_no_network_calls(self) -> None:
        _write(self.repo, "support.html", "<!doctype html><html><body>support v2</body></html>\n")
        _write(self.repo, "extra.html", "<!doctype html><html><body>noncanonical</body></html>\n")
        _write(self.repo, "js/main.js", "console.log('v2');\n")
        _write(
            self.repo,
            "sitemap.xml",
            _make_sitemap_xml(
                [
                    (f"{ORIGIN}/", "2026-12-26"),
                    (f"{ORIGIN}/support.html", "2026-12-28"),
                    (f"{ORIGIN}/legal/privacy.html", None),
                    (f"{ORIGIN}/docs/", None),
                ]
            ).replace("2026-12-26", "2026-12-25"),
        )
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "mixed changes")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        with (
            patch.object(sd, "default_http_get", self._forbid_get),
            patch.object(sd, "default_http_post_json", self._forbid_post),
        ):
            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                rc = sd.main(
                    [
                        "--root",
                        str(self.repo),
                        "--before",
                        self.before_sha,
                        "--after",
                        after_sha,
                        "--json",
                    ]
                )
        self.assertEqual(rc, 0)
        payload = json.loads(stdout_buf.getvalue())
        self.assertFalse(payload["submitted"])
        self.assertEqual(payload["planned_urls"], [f"{ORIGIN}/support.html"])
        excluded_paths = {item["path"]: item["reason"] for item in payload["excluded"]}
        self.assertEqual(excluded_paths["extra.html"], "noncanonical HTML")
        self.assertEqual(excluded_paths["sitemap.xml"], "non-HTML")
        self.assertEqual(excluded_paths["js/main.js"], "non-HTML")
        self.assertIn("js/main.js", payload["js_files_changed"])
        self.assertTrue(any("JS-only" in note for note in payload["notes"]))

    def test_plan_excludes_removed_html_and_includes_added_canonical_html(self) -> None:
        _write(self.repo, "guide.html", "<!doctype html><html><body>guide</body></html>\n")
        (self.repo / "docs/index.html").unlink()
        items = [
            (f"{ORIGIN}/", "2026-12-26"),
            (f"{ORIGIN}/support.html", "2026-12-28"),
            (f"{ORIGIN}/legal/privacy.html", None),
            (f"{ORIGIN}/guide.html", None),
        ]
        _write(self.repo, "sitemap.xml", _make_sitemap_xml(items))
        _write(self.repo, "sitemap.txt", "\n".join(url for url, _ in items) + "\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "add guide remove docs")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        _, plan = sd.build_plan(self.repo, self.before_sha, after_sha, today=TEST_TODAY)
        self.assertEqual(plan.planned_urls, (f"{ORIGIN}/guide.html",))
        removed = [e for e in plan.excluded if e.path == "docs/index.html"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0].reason, "removed")

    def test_plan_rejects_invalid_ref_and_reversed_ancestry(self) -> None:
        _write(self.repo, "support.html", "<!doctype html><html><body>support v2</body></html>\n")
        _git(self.repo, "add", "support.html")
        _git(self.repo, "commit", "-m", "update support")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "Invalid --before"):
            sd.build_plan(self.repo, "does-not-exist", after_sha, today=TEST_TODAY)

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "ancestor"):
            sd.build_plan(self.repo, after_sha, self.before_sha, today=TEST_TODAY)

    def test_submit_gates_reject_missing_or_wrong_confirmation(self) -> None:
        _write(self.repo, "support.html", "<!doctype html><html><body>support v2</body></html>\n")
        _git(self.repo, "add", "support.html")
        _git(self.repo, "commit", "-m", "update support")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = sd.main(
                [
                    "--root",
                    str(self.repo),
                    "--before",
                    self.before_sha,
                    "--after",
                    after_sha,
                    "--submit",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("--confirm-published", err_buf.getvalue())

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = sd.main(
                [
                    "--root",
                    str(self.repo),
                    "--before",
                    self.before_sha,
                    "--after",
                    after_sha,
                    "--confirm-published",
                    after_sha,
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("--submit", err_buf.getvalue())

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "does not match --after"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                after_sha,
                self.before_sha,
                today=TEST_TODAY,
                http_get=self._forbid_get,
                http_post_json=self._forbid_post,
            )

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "full 40-character"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                after_sha,
                after_sha[:12],
                today=TEST_TODAY,
                http_get=self._forbid_get,
                http_post_json=self._forbid_post,
            )

    def test_submit_rejects_head_mismatch_and_dirty_metadata(self) -> None:
        _write(self.repo, "support.html", "<!doctype html><html><body>support v2</body></html>\n")
        _git(self.repo, "add", "support.html")
        _git(self.repo, "commit", "-m", "commit 2")
        mid_sha = _git(self.repo, "rev-parse", "HEAD")

        _write(self.repo, "index.html", "<!doctype html><html><body>home v2</body></html>\n")
        _git(self.repo, "add", "index.html")
        _git(self.repo, "commit", "-m", "commit 3")
        head_sha = _git(self.repo, "rev-parse", "HEAD")

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "Local HEAD"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                mid_sha,
                mid_sha,
                today=TEST_TODAY,
                http_get=self._forbid_get,
                http_post_json=self._forbid_post,
            )

        _write(
            self.repo,
            "robots.txt",
            f"User-agent: *\nAllow: /\nSitemap: {ORIGIN}/sitemap.xml\nSitemap: {ORIGIN}/sitemap.txt\n# dirty\n",
        )
        with self.assertRaisesRegex(sd.SeoDiscoveryError, "robots.txt"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                head_sha,
                head_sha,
                today=TEST_TODAY,
                http_get=self._forbid_get,
                http_post_json=self._forbid_post,
            )

    def test_submit_with_zero_changes_makes_no_network_calls(self) -> None:
        _write(self.repo, "README.md", "docs only\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "docs only")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        res = sd.submit_plan(
            self.repo,
            self.before_sha,
            after_sha,
            after_sha,
            today=TEST_TODAY,
            http_get=self._forbid_get,
            http_post_json=self._forbid_post,
        )
        self.assertEqual(res["status"], "no_changes")
        self.assertFalse(res["submitted"])

    def test_submit_mock_success_200_and_202(self) -> None:
        page_bytes = b"<!doctype html><html><body>support v2</body></html>\n"
        key_bytes = f"{KEY}\n".encode("utf-8")
        _write(self.repo, "support.html", page_bytes)
        _git(self.repo, "add", "support.html")
        _git(self.repo, "commit", "-m", "update support")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        responses = {
            f"{ORIGIN}/{KEY_FILE}": sd.HttpResponse(f"{ORIGIN}/{KEY_FILE}", 200, key_bytes),
            f"{ORIGIN}/support.html": sd.HttpResponse(f"{ORIGIN}/support.html", 200, page_bytes),
        }

        for status_code in (200, 202):
            with self.subTest(post_status=status_code):
                posts: list[tuple[str, dict[str, object]]] = []

                def fake_get(url: str, headers: dict[str, str]) -> sd.HttpResponse:
                    return responses[url]

                def fake_post(
                    url: str, payload: dict[str, object], headers: dict[str, str]
                ) -> sd.HttpResponse:
                    posts.append((url, payload))
                    return sd.HttpResponse(url, status_code, b"")

                res = sd.submit_plan(
                    self.repo,
                    self.before_sha,
                    after_sha,
                    after_sha,
                    today=TEST_TODAY,
                    http_get=fake_get,
                    http_post_json=fake_post,
                )
                self.assertEqual(res["status"], "notification_accepted")
                self.assertTrue(res["submitted"])
                self.assertEqual(res["http_status"], status_code)
                self.assertIn("NOT indexed", str(res["message"]))
                self.assertEqual(len(posts), 1)
                self.assertEqual(posts[0][0], sd.INDEXNOW_ENDPOINT)
                self.assertEqual(
                    posts[0][1],
                    {
                        "host": HOST,
                        "key": KEY,
                        "keyLocation": f"{ORIGIN}/{KEY_FILE}",
                        "urlList": [f"{ORIGIN}/support.html"],
                    },
                )

    def test_submit_rejects_redirect_and_byte_mismatch_without_post(self) -> None:
        page_bytes = b"<!doctype html><html><body>support v2</body></html>\n"
        key_bytes = f"{KEY}\n".encode("utf-8")
        _write(self.repo, "support.html", page_bytes)
        _git(self.repo, "add", "support.html")
        _git(self.repo, "commit", "-m", "update support")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        # Redirect on page
        def redirect_get(url: str, headers: dict[str, str]) -> sd.HttpResponse:
            if url.endswith(KEY_FILE):
                return sd.HttpResponse(url, 200, key_bytes)
            return sd.HttpResponse(f"{ORIGIN}/other.html", 301, page_bytes)

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "verification failed"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                after_sha,
                after_sha,
                today=TEST_TODAY,
                http_get=redirect_get,
                http_post_json=self._forbid_post,
            )

        # Byte mismatch on page
        def mismatch_get(url: str, headers: dict[str, str]) -> sd.HttpResponse:
            if url.endswith(KEY_FILE):
                return sd.HttpResponse(url, 200, key_bytes)
            return sd.HttpResponse(url, 200, b"stale cached bytes")

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "do not match"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                after_sha,
                after_sha,
                today=TEST_TODAY,
                http_get=mismatch_get,
                http_post_json=self._forbid_post,
            )

    def test_submit_http_failure_does_not_retry(self) -> None:
        page_bytes = b"<!doctype html><html><body>support v2</body></html>\n"
        key_bytes = f"{KEY}\n".encode("utf-8")
        _write(self.repo, "support.html", page_bytes)
        _git(self.repo, "add", "support.html")
        _git(self.repo, "commit", "-m", "update support")
        after_sha = _git(self.repo, "rev-parse", "HEAD")

        attempts = 0

        def fake_get(url: str, headers: dict[str, str]) -> sd.HttpResponse:
            body = key_bytes if url.endswith(KEY_FILE) else page_bytes
            return sd.HttpResponse(url, 200, body)

        def failing_post(
            url: str, payload: dict[str, object], headers: dict[str, str]
        ) -> sd.HttpResponse:
            nonlocal attempts
            attempts += 1
            return sd.HttpResponse(url, 503, b"service unavailable")

        with self.assertRaisesRegex(sd.SeoDiscoveryError, "no retry"):
            sd.submit_plan(
                self.repo,
                self.before_sha,
                after_sha,
                after_sha,
                today=TEST_TODAY,
                http_get=fake_get,
                http_post_json=failing_post,
            )
        self.assertEqual(attempts, 1)

    def test_cli_check_works_from_any_cwd(self) -> None:
        old_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as other_dir:
            try:
                os.chdir(other_dir)
                stdout_buf = io.StringIO()
                with redirect_stdout(stdout_buf):
                    rc = sd.main(["--check"])
            finally:
                os.chdir(old_cwd)
        self.assertEqual(rc, 0)
        self.assertIn("OK:", stdout_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
