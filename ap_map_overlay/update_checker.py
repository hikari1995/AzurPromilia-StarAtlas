"""Anonymous, read-only desktop release checks. All network I/O runs on demand."""
from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPException
import json
import logging
import os
import re
from threading import Thread, Timer
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from .app_meta import APP_VERSION

UPDATE_CHECK_URL = ""
STARTUP_DELAY_MS = 3000
_MAX_RESPONSE = 64 * 1024
_MAX_CHANGELOG_CHARS = 2000
log = logging.getLogger(__name__)

_NUMBER = r"(0|[1-9][0-9]*)"
_IDS = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
_SEMVER = re.compile(rf"[vV]?{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-({_IDS}))?(?:\+{_IDS})?")


def _version_key(version):
    if not isinstance(version, str) or len(version) > 128:
        raise ValueError("invalid version")
    match = _SEMVER.fullmatch(version.strip())
    if not match:
        raise ValueError("invalid version")
    major, minor, patch, prerelease = match.groups()
    parts = []
    if prerelease:
        for part in prerelease.split("."):
            if part.isdigit() and len(part) > 1 and part.startswith("0"):
                raise ValueError("invalid prerelease")
            parts.append((0, int(part)) if part.isdigit() else (1, part))
    return int(major), int(minor), int(patch), prerelease is None, parts


def is_newer_version(latest: str, current: str) -> bool:
    try:
        return _version_key(latest) > _version_key(current)
    except ValueError:
        return False


@dataclass(frozen=True)
class UpdateResult:
    status: str
    version: str = ""
    download_url: str = ""
    changelog: str = ""


def _sanitize_changelog(value) -> str:
    if not isinstance(value, str):
        return ""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(ch for ch in normalized if ch in ("\n", "\t") or (ord(ch) >= 32 and ord(ch) != 127)).strip()
    if len(cleaned) > _MAX_CHANGELOG_CHARS:
        return cleaned[: _MAX_CHANGELOG_CHARS - 1].rstrip() + "…"
    return cleaned


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _web_url(value):
    if not isinstance(value, str) or "\\" in value or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("invalid URL")
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        raise ValueError("invalid URL")
    return url


def clear_cached_update(db) -> None:
    if db is not None and hasattr(db, "_cached_update_result"):
        setattr(db, "_cached_update_result", None)


def get_cached_update(db) -> dict | None:
    if db is None or not getattr(db, "auto_check_update", True):
        clear_cached_update(db)
        return None
    res = getattr(db, "_cached_update_result", None)
    if isinstance(res, UpdateResult) and res.status == "available":
        return {
            "version": res.version,
            "download_url": res.download_url,
            "changelog": res.changelog,
        }
    return None


def check_for_update(db, *, automatic=False) -> UpdateResult:
    if not db.auto_check_update or (automatic and os.getenv("AP_DISABLE_UPDATE_CHECK") == "1"):
        if not db.auto_check_update:
            clear_cached_update(db)
        return UpdateResult("disabled")
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", db.install_id):
            raise ValueError("missing local ID")
        endpoint = _web_url(os.environ.get("AP_UPDATE_CHECK_URL", UPDATE_CHECK_URL))
        query = urlencode({"v": APP_VERSION, "cid": db.install_id})
        url = endpoint._replace(query=query, fragment="").geturl()
        request = Request(url, headers={"User-Agent": f"XingtuDesktop/{APP_VERSION.lstrip('v')}"})
        with build_opener(_NoRedirect()).open(request, timeout=4.0) as response:
            if response.status != 200:
                raise ValueError("unexpected status")
            data = response.read(_MAX_RESPONSE + 1)
        if len(data) > _MAX_RESPONSE:
            raise ValueError("oversized response")
        release = json.loads(data)
        if not isinstance(release, dict) or release.get("ok", True) is not True:
            raise ValueError("invalid release")
        latest = release.get("latest_version")
        if _version_key(latest) > _version_key(APP_VERSION):
            link = release.get("download_url")
            _web_url(link)
            changelog = _sanitize_changelog(release.get("changelog"))
            res = UpdateResult("available", "v" + latest.strip().lstrip("vV"), link, changelog)
            if db.auto_check_update:
                setattr(db, "_cached_update_result", res)
            return res
        clear_cached_update(db)
        return UpdateResult("current", APP_VERSION)
    except (OSError, HTTPException, ValueError, RecursionError) as error:
        if isinstance(error, HTTPError):
            error.close()
        # Exceptions can contain the full request URL, including the local ID.
        log.info("更新检查失败（%s）", type(error).__name__)
        return UpdateResult("failed")


def automatic_check_enabled(db) -> bool:
    return db.auto_check_update and os.getenv("AP_DISABLE_UPDATE_CHECK") != "1"


def schedule_headless_check(db):
    if not automatic_check_enabled(db):
        return None

    def check():
        result = check_for_update(db, automatic=True)
        if result.status == "available":
            log.info("发现新版 %s", result.version)

    timer = Timer(STARTUP_DELAY_MS / 1000, check)
    timer.name = "xingtu-update-check"
    timer.daemon = True
    timer.start()
    return timer


def start_check(db, callback, *, automatic=False) -> None:
    def run():
        callback(check_for_update(db, automatic=automatic))

    Thread(target=run, name="xingtu-update-check", daemon=True).start()
