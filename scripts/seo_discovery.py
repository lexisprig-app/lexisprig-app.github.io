#!/usr/bin/env python3
"""Offline SEO discovery checks, git-diff dry-run planning, and gated IndexNow submission."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

SITE_HOST = "lexisprig-app.github.io"
SITE_ORIGIN = f"https://{SITE_HOST}"
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
SITEMAP_XML_URL = f"{SITE_ORIGIN}/sitemap.xml"
SITEMAP_TXT_URL = f"{SITE_ORIGIN}/sitemap.txt"
INDEXNOW_KEY = "c09d7c1834441c2ba8c74b380a322360"
INDEXNOW_KEY_FILENAME = f"{INDEXNOW_KEY}.txt"
INDEXNOW_KEY_URL = f"{SITE_ORIGIN}/{INDEXNOW_KEY_FILENAME}"
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
DEFAULT_ROOT = Path(__file__).resolve().parent.parent

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
JS_REVIEW_NOTE = (
    "JS-only page updates are deliberately not guessed from git diff; "
    "review and approve those canonical URLs separately."
)


class SeoDiscoveryError(Exception):
    """Raised when validation, planning, or gated submission fails closed."""


@dataclass(frozen=True)
class SitemapEntry:
    loc: str
    rel_path: str
    lastmod: str | None = None


@dataclass(frozen=True)
class CheckResult:
    entries: tuple[SitemapEntry, ...]
    sitemap_xml_url: str
    sitemap_txt_url: str
    key_filename: str
    key_url: str


@dataclass(frozen=True)
class ExcludedChange:
    path: str
    status: str
    reason: str


@dataclass(frozen=True)
class PlanResult:
    before_sha: str
    after_sha: str
    planned_urls: tuple[str, ...]
    planned_paths: dict[str, str]
    excluded: tuple[ExcludedChange, ...]
    js_files_changed: tuple[str, ...]
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class HttpResponse:
    url: str
    status: int
    body: bytes


HttpGetFn = Callable[[str, dict[str, str]], HttpResponse]
HttpPostJsonFn = Callable[[str, dict[str, object], dict[str, str]], HttpResponse]


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def default_http_get(url: str, headers: dict[str, str], timeout: float = 15.0) -> HttpResponse:
    opener = build_opener(_NoRedirectHandler())
    req = Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return HttpResponse(url=resp.geturl(), status=resp.status, body=resp.read())
    except HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return HttpResponse(url=exc.geturl() or url, status=exc.code, body=body)
    except URLError as exc:
        raise SeoDiscoveryError(f"GET {url} failed: {exc.reason}") from exc


def default_http_post_json(
    url: str,
    payload: dict[str, object],
    headers: dict[str, str],
    timeout: float = 15.0,
) -> HttpResponse:
    opener = build_opener(_NoRedirectHandler())
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8", **headers}
    req = Request(url, data=data, headers=req_headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return HttpResponse(url=resp.geturl(), status=resp.status, body=resp.read())
    except HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return HttpResponse(url=exc.geturl() or url, status=exc.code, body=body)
    except URLError as exc:
        raise SeoDiscoveryError(f"POST {url} failed without retry: {exc.reason}") from exc


def _resolve_under_root(root: Path, rel_path: str) -> Path:
    root_resolved = root.resolve()
    target = (root_resolved / rel_path).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise SeoDiscoveryError(f"Path escapes repository root: {rel_path}") from exc
    return target


def validate_canonical_url(
    url: str,
    root: Path,
    site_host: str = SITE_HOST,
) -> str:
    """Validate a canonical URL and return its repo-relative target file path."""
    if not url or url != url.strip():
        raise SeoDiscoveryError(f"Invalid empty or padded canonical URL: {url!r}")
    if "?" in url or "#" in url:
        raise SeoDiscoveryError(f"Canonical URL must not contain query or fragment: {url}")

    parts = urlsplit(url)
    if parts.scheme != "https":
        raise SeoDiscoveryError(f"Canonical URL must use HTTPS: {url}")
    if parts.netloc != site_host or parts.hostname != site_host:
        raise SeoDiscoveryError(
            f"Canonical URL host must be {site_host!r}, got {parts.netloc!r}: {url}"
        )
    if parts.query or parts.fragment:
        raise SeoDiscoveryError(f"Canonical URL must not contain query or fragment: {url}")
    if not parts.path.startswith("/"):
        raise SeoDiscoveryError(f"Canonical URL path must start with '/': {url}")
    if "\\" in parts.path:
        raise SeoDiscoveryError(f"Canonical URL path must not contain backslashes: {url}")

    segments = [seg for seg in parts.path.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise SeoDiscoveryError(f"Canonical URL path must not contain dot segments: {url}")

    if parts.path == "/":
        rel_path = "index.html"
    elif parts.path.endswith("/"):
        rel_path = "/".join([*segments, "index.html"])
    else:
        rel_path = "/".join(segments)

    target = _resolve_under_root(root, rel_path)
    if target.is_dir():
        rel_path = f"{rel_path}/index.html"
        target = _resolve_under_root(root, rel_path)

    if not target.is_file():
        raise SeoDiscoveryError(f"Canonical URL has no local file ({rel_path}): {url}")
    return rel_path


def _parse_sitemap_xml(
    root: Path,
    site_host: str,
    today: date,
) -> tuple[SitemapEntry, ...]:
    sitemap_path = _resolve_under_root(root, "sitemap.xml")
    if not sitemap_path.is_file():
        raise SeoDiscoveryError("Missing sitemap.xml")

    try:
        xml_bytes = sitemap_path.read_bytes()
        xml_text = xml_bytes.decode("utf-8")
        tree_root = ET.fromstring(xml_text)
    except (UnicodeDecodeError, ET.ParseError) as exc:
        raise SeoDiscoveryError(f"Invalid UTF-8 or XML in sitemap.xml: {exc}") from exc

    expected_root_tag = f"{{{SITEMAP_NS}}}urlset"
    if tree_root.tag != expected_root_tag:
        raise SeoDiscoveryError(
            f"sitemap.xml root element must be {expected_root_tag}, got {tree_root.tag}"
        )

    url_tag = f"{{{SITEMAP_NS}}}url"
    loc_tag = f"{{{SITEMAP_NS}}}loc"
    lastmod_tag = f"{{{SITEMAP_NS}}}lastmod"

    entries: list[SitemapEntry] = []
    seen_locs: set[str] = set()

    for url_el in tree_root:
        if url_el.tag != url_tag:
            raise SeoDiscoveryError(f"Unexpected element in sitemap.xml urlset: {url_el.tag}")

        locs = url_el.findall(loc_tag)
        if len(locs) != 1:
            raise SeoDiscoveryError(f"Each <url> must have exactly one <loc>, found {len(locs)}")
        loc = locs[0].text or ""
        if loc in seen_locs:
            raise SeoDiscoveryError(f"Duplicate <loc> in sitemap.xml: {loc}")
        rel_path = validate_canonical_url(loc, root=root, site_host=site_host)

        lastmods = url_el.findall(lastmod_tag)
        if len(lastmods) > 1:
            raise SeoDiscoveryError(f"Duplicate <lastmod> for {loc}")
        lastmod: str | None = None
        if len(lastmods) == 1:
            lastmod = lastmods[0].text or ""
            if lastmod != lastmod.strip() or not DATE_RE.fullmatch(lastmod):
                raise SeoDiscoveryError(f"Invalid <lastmod> date format for {loc}: {lastmod!r}")
            try:
                parsed = date.fromisoformat(lastmod)
            except ValueError as exc:
                raise SeoDiscoveryError(
                    f"Invalid calendar <lastmod> date for {loc}: {lastmod!r}"
                ) from exc
            if parsed > today:
                raise SeoDiscoveryError(
                    f"Future <lastmod> date {lastmod} exceeds {today.isoformat()} for {loc}"
                )

        seen_locs.add(loc)
        entries.append(SitemapEntry(loc=loc, rel_path=rel_path, lastmod=lastmod))

    if not entries:
        raise SeoDiscoveryError("sitemap.xml contains no URLs")

    return tuple(entries)


def _parse_sitemap_txt(root: Path) -> tuple[str, ...]:
    txt_path = _resolve_under_root(root, "sitemap.txt")
    if not txt_path.is_file():
        raise SeoDiscoveryError("Missing sitemap.txt")

    try:
        content = txt_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SeoDiscoveryError(f"sitemap.txt must be valid UTF-8: {exc}") from exc

    if not content:
        raise SeoDiscoveryError("sitemap.txt is empty")

    lines = content.splitlines()
    if any(line == "" for line in lines):
        raise SeoDiscoveryError("sitemap.txt must not contain blank lines")
    return tuple(lines)


def _validate_robots_txt(root: Path, sitemap_xml_url: str, sitemap_txt_url: str) -> None:
    robots_path = _resolve_under_root(root, "robots.txt")
    if not robots_path.is_file():
        raise SeoDiscoveryError("Missing robots.txt")

    try:
        content = robots_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SeoDiscoveryError(f"robots.txt must be valid UTF-8: {exc}") from exc

    sitemap_lines = {line.strip() for line in content.splitlines() if line.strip().startswith("Sitemap:")}
    expected_xml = f"Sitemap: {sitemap_xml_url}"
    expected_txt = f"Sitemap: {sitemap_txt_url}"
    if expected_xml not in sitemap_lines:
        raise SeoDiscoveryError(f"robots.txt is missing exact directive: {expected_xml}")
    if expected_txt not in sitemap_lines:
        raise SeoDiscoveryError(f"robots.txt is missing exact directive: {expected_txt}")


def _validate_indexnow_key_file(root: Path, expected_key: str) -> str:
    key_filename = f"{expected_key}.txt"
    key_path = _resolve_under_root(root, key_filename)
    if not key_path.is_file():
        raise SeoDiscoveryError(f"Missing IndexNow public key file: {key_filename}")

    try:
        content = key_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SeoDiscoveryError(f"{key_filename} must be valid UTF-8: {exc}") from exc

    normalized = content.removesuffix("\r\n").removesuffix("\n")
    if normalized != expected_key:
        raise SeoDiscoveryError(
            f"IndexNow key file {key_filename} content does not match expected key"
        )
    return key_filename


def run_check(
    root: Path = DEFAULT_ROOT,
    *,
    site_host: str = SITE_HOST,
    indexnow_key: str = INDEXNOW_KEY,
    today: date | None = None,
) -> CheckResult:
    """Validate sitemap.xml, sitemap.txt, robots.txt, local targets, and IndexNow key file."""
    effective_today = today if today is not None else date.today()
    origin = f"https://{site_host}"
    sitemap_xml_url = f"{origin}/sitemap.xml"
    sitemap_txt_url = f"{origin}/sitemap.txt"
    key_url = f"{origin}/{indexnow_key}.txt"

    entries = _parse_sitemap_xml(root, site_host=site_host, today=effective_today)
    txt_urls = _parse_sitemap_txt(root)

    if len(set(txt_urls)) != len(txt_urls):
        raise SeoDiscoveryError("sitemap.txt contains duplicate URLs")

    xml_urls = tuple(entry.loc for entry in entries)
    if txt_urls != xml_urls:
        raise SeoDiscoveryError(
            "sitemap.txt does not match sitemap.xml URL list and order exactly"
        )

    _validate_robots_txt(root, sitemap_xml_url=sitemap_xml_url, sitemap_txt_url=sitemap_txt_url)
    key_filename = _validate_indexnow_key_file(root, expected_key=indexnow_key)

    return CheckResult(
        entries=entries,
        sitemap_xml_url=sitemap_xml_url,
        sitemap_txt_url=sitemap_txt_url,
        key_filename=key_filename,
        key_url=key_url,
    )


def _run_git(root: Path, args: list[str], *, text: bool = True) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(root),
            shell=False,
            capture_output=True,
            text=text,
            check=False,
        )
    except OSError as exc:
        raise SeoDiscoveryError(f"Failed to execute git: {exc}") from exc


def _resolve_commit(root: Path, ref: str, label: str) -> str:
    if not ref or ref.startswith("-"):
        raise SeoDiscoveryError(f"Invalid {label} git ref: {ref!r}")
    proc = _run_git(root, ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"])
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "unknown git error"
        raise SeoDiscoveryError(f"Invalid {label} commit ref {ref!r}: {err}")
    sha = proc.stdout.strip()
    if not FULL_SHA_RE.fullmatch(sha):
        raise SeoDiscoveryError(f"Resolved {label} SHA is not a full 40-char hex SHA: {sha!r}")
    return sha


def _read_git_blob(root: Path, commit_sha: str, rel_path: str) -> bytes:
    proc = _run_git(root, ["show", f"{commit_sha}:{rel_path}"], text=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip() or "missing object"
        raise SeoDiscoveryError(f"Could not read {rel_path} at commit {commit_sha}: {err}")
    return proc.stdout


def build_plan(
    root: Path,
    before_ref: str,
    after_ref: str,
    *,
    site_host: str = SITE_HOST,
    indexnow_key: str = INDEXNOW_KEY,
    today: date | None = None,
) -> tuple[CheckResult, PlanResult]:
    """Compute a dry-run IndexNow URL plan from git diff between two commits."""
    check = run_check(root, site_host=site_host, indexnow_key=indexnow_key, today=today)
    before_sha = _resolve_commit(root, before_ref, "--before")
    after_sha = _resolve_commit(root, after_ref, "--after")

    ancestry = _run_git(root, ["merge-base", "--is-ancestor", before_sha, after_sha])
    if ancestry.returncode != 0:
        raise SeoDiscoveryError(
            f"Commit {before_sha} is not an ancestor of {after_sha}"
        )

    diff_proc = _run_git(
        root,
        ["diff", "--name-status", "--no-renames", "-z", before_sha, after_sha],
        text=False,
    )
    if diff_proc.returncode != 0:
        err = diff_proc.stderr.decode("utf-8", errors="replace").strip() or "git diff failed"
        raise SeoDiscoveryError(f"git diff failed: {err}")

    path_to_entry = {entry.rel_path: entry for entry in check.entries}
    raw_tokens = [tok for tok in diff_proc.stdout.split(b"\x00") if tok]
    if len(raw_tokens) % 2 != 0:
        raise SeoDiscoveryError("Unexpected git diff --name-status -z output format")

    included_paths: set[str] = set()
    excluded: list[ExcludedChange] = []
    js_files_changed: list[str] = []

    for idx in range(0, len(raw_tokens), 2):
        status = raw_tokens[idx].decode("utf-8", errors="replace")
        rel_path = raw_tokens[idx + 1].decode("utf-8", errors="replace")

        if rel_path.endswith(".js") or rel_path.endswith(".mjs"):
            js_files_changed.append(rel_path)

        if status.startswith("D"):
            excluded.append(ExcludedChange(path=rel_path, status=status, reason="removed"))
            continue

        if status not in ("A", "M"):
            excluded.append(ExcludedChange(path=rel_path, status=status, reason="unsupported status"))
            continue

        if not rel_path.lower().endswith(".html"):
            excluded.append(ExcludedChange(path=rel_path, status=status, reason="non-HTML"))
            continue

        if rel_path not in path_to_entry:
            excluded.append(ExcludedChange(path=rel_path, status=status, reason="noncanonical HTML"))
            continue

        included_paths.add(rel_path)

    planned_urls: list[str] = []
    planned_paths: dict[str, str] = {}
    for entry in check.entries:
        if entry.rel_path in included_paths:
            planned_urls.append(entry.loc)
            planned_paths[entry.loc] = entry.rel_path

    notes: list[str] = []
    if js_files_changed:
        notes.append(JS_REVIEW_NOTE)
    if not planned_urls:
        notes.append("No changed or newly added canonical HTML pages; no submission needed.")

    plan = PlanResult(
        before_sha=before_sha,
        after_sha=after_sha,
        planned_urls=tuple(planned_urls),
        planned_paths=planned_paths,
        excluded=tuple(excluded),
        js_files_changed=tuple(js_files_changed),
        notes=tuple(notes),
    )
    return check, plan


def submit_plan(
    root: Path,
    before_ref: str,
    after_ref: str,
    confirm_published: str,
    *,
    site_host: str = SITE_HOST,
    indexnow_key: str = INDEXNOW_KEY,
    endpoint: str = INDEXNOW_ENDPOINT,
    today: date | None = None,
    http_get: HttpGetFn = default_http_get,
    http_post_json: HttpPostJsonFn = default_http_post_json,
) -> dict[str, object]:
    """Verify published state against git after SHA and submit approved URLs to IndexNow."""
    if not FULL_SHA_RE.fullmatch(confirm_published):
        raise SeoDiscoveryError(
            "--confirm-published must be the exact full 40-character lowercase commit SHA"
        )

    check, plan = build_plan(
        root,
        before_ref,
        after_ref,
        site_host=site_host,
        indexnow_key=indexnow_key,
        today=today,
    )

    if confirm_published != plan.after_sha:
        raise SeoDiscoveryError(
            f"--confirm-published {confirm_published} does not match --after {plan.after_sha}"
        )

    head_sha = _resolve_commit(root, "HEAD", "HEAD")
    if head_sha != plan.after_sha:
        raise SeoDiscoveryError(
            f"Local HEAD ({head_sha}) does not match --after ({plan.after_sha})"
        )

    metadata_paths = (
        "sitemap.xml",
        "sitemap.txt",
        "robots.txt",
        check.key_filename,
    )
    for rel_path in metadata_paths:
        local_bytes = _resolve_under_root(root, rel_path).read_bytes()
        git_bytes = _read_git_blob(root, plan.after_sha, rel_path)
        if local_bytes != git_bytes:
            raise SeoDiscoveryError(
                f"Working-tree file {rel_path} does not match git commit {plan.after_sha}"
            )

    if not plan.planned_urls:
        return {
            "mode": "submit",
            "status": "no_changes",
            "submitted": False,
            "before": plan.before_sha,
            "after": plan.after_sha,
            "planned_urls": [],
            "excluded": [vars(item) for item in plan.excluded],
            "notes": list(plan.notes),
            "message": "No canonical HTML URLs changed; zero network requests made.",
        }

    fetch_headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}

    key_git_bytes = _read_git_blob(root, plan.after_sha, check.key_filename)
    key_resp = http_get(check.key_url, fetch_headers)
    if key_resp.status != 200 or key_resp.url != check.key_url:
        raise SeoDiscoveryError(
            f"Live key verification failed for {check.key_url}: "
            f"status={key_resp.status}, resolved_url={key_resp.url}"
        )
    if key_resp.body != key_git_bytes:
        raise SeoDiscoveryError(
            f"Live key bytes for {check.key_url} do not match git commit {plan.after_sha}"
        )

    for url in plan.planned_urls:
        rel_path = plan.planned_paths[url]
        expected_bytes = _read_git_blob(root, plan.after_sha, rel_path)
        resp = http_get(url, fetch_headers)
        if resp.status != 200 or resp.url != url:
            raise SeoDiscoveryError(
                f"Live page verification failed for {url}: "
                f"status={resp.status}, resolved_url={resp.url}"
            )
        if resp.body != expected_bytes:
            raise SeoDiscoveryError(
                f"Live page bytes for {url} do not match {rel_path} at commit {plan.after_sha}"
            )

    payload: dict[str, object] = {
        "host": site_host,
        "key": indexnow_key,
        "keyLocation": check.key_url,
        "urlList": list(plan.planned_urls),
    }

    post_resp = http_post_json(endpoint, payload, {})
    if post_resp.status not in (200, 202):
        raise SeoDiscoveryError(
            f"IndexNow POST to {endpoint} returned HTTP {post_resp.status}; "
            "no retry was attempted and notification acceptance is uncertain."
        )

    return {
        "mode": "submit",
        "status": "notification_accepted",
        "submitted": True,
        "http_status": post_resp.status,
        "endpoint": endpoint,
        "before": plan.before_sha,
        "after": plan.after_sha,
        "planned_urls": list(plan.planned_urls),
        "excluded": [vars(item) for item in plan.excluded],
        "notes": list(plan.notes),
        "message": (
            f"IndexNow notification accepted (HTTP {post_resp.status}); "
            "this means notified, NOT indexed."
        ),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate sitemap/robots/IndexNow key files, plan dry-run URL updates from git diff, "
            "or submit verified published URLs to IndexNow."
        )
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate sitemap.xml, sitemap.txt, robots.txt, local targets, and IndexNow key (default).",
    )
    parser.add_argument("--before", help="Base git commit ref for dry-run or submit plan.")
    parser.add_argument("--after", help="Target git commit ref for dry-run or submit plan.")
    parser.add_argument(
        "--submit",
        action="store_true",
        help="Actually verify live URLs and POST planned URLs to IndexNow (requires --confirm-published).",
    )
    parser.add_argument(
        "--confirm-published",
        help="Exact full 40-character --after commit SHA confirming publication before POST.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON.",
    )
    return parser


def _format_plain(data: dict[str, object]) -> str:
    mode = data.get("mode")
    if mode == "check":
        return (
            f"OK: validated {data['url_count']} canonical URLs across sitemap.xml, "
            f"sitemap.txt, robots.txt, local files, and {data['key_filename']}."
        )
    lines = [
        f"Mode: {mode}",
        f"Status: {data['status']}",
        f"Before: {data['before']}",
        f"After: {data['after']}",
        f"Submitted: {data['submitted']}",
    ]
    planned = data.get("planned_urls") or []
    lines.append(f"Planned URLs ({len(planned)}):")
    for url in planned:
        lines.append(f"  - {url}")
    excluded = data.get("excluded") or []
    if excluded:
        lines.append(f"Excluded changes ({len(excluded)}):")
        for item in excluded:
            lines.append(f"  - [{item['status']}] {item['path']} ({item['reason']})")
    for note in data.get("notes") or []:
        lines.append(f"Note: {note}")
    if "message" in data:
        lines.append(str(data["message"]))
    return "\n".join(lines)


def _emit(data: dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(_format_plain(data))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = args.root.resolve()

    try:
        has_before = args.before is not None
        has_after = args.after is not None
        has_confirm = args.confirm_published is not None

        if has_before != has_after:
            raise SeoDiscoveryError("Both --before and --after must be provided together.")
        if args.submit and not (has_before and has_after):
            raise SeoDiscoveryError("--submit requires both --before and --after.")
        if args.submit and not has_confirm:
            raise SeoDiscoveryError("--submit requires --confirm-published FULL_AFTER_SHA.")
        if has_confirm and not args.submit:
            raise SeoDiscoveryError("--confirm-published requires --submit.")

        if args.submit:
            result = submit_plan(
                root,
                args.before,
                args.after,
                args.confirm_published,
            )
            _emit(result, as_json=args.json)
            return 0

        if has_before and has_after:
            _, plan = build_plan(root, args.before, args.after)
            result = {
                "mode": "dry-run",
                "status": "no_changes" if not plan.planned_urls else "planned",
                "submitted": False,
                "before": plan.before_sha,
                "after": plan.after_sha,
                "planned_urls": list(plan.planned_urls),
                "excluded": [vars(item) for item in plan.excluded],
                "js_files_changed": list(plan.js_files_changed),
                "notes": list(plan.notes),
                "message": "Dry-run only; no network requests made.",
            }
            _emit(result, as_json=args.json)
            return 0

        check = run_check(root)
        result = {
            "mode": "check",
            "status": "ok",
            "url_count": len(check.entries),
            "urls": [entry.loc for entry in check.entries],
            "key_filename": check.key_filename,
        }
        _emit(result, as_json=args.json)
        return 0
    except SeoDiscoveryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
