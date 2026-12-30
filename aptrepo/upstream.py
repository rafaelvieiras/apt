"""Resolve and download upstream releases (GitHub releases or a version manifest)."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import debversion

API = os.environ.get("APTREPO_GITHUB_API", "https://api.github.com").rstrip("/")
UA = "rafaelvieiras-apt/0.1 (+https://github.com/rafaelvieiras/apt)"


class UpstreamError(RuntimeError):
    pass


class NoMatchingAsset(UpstreamError):
    """The release exists, but none of its assets matches the recipe's pattern.

    Kept apart from the other upstream failures because it is not a broken run:
    the release is real and the last published version still works. It is a recipe
    that fell behind the upstream naming, and the publish only warns about it.
    """


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str | None  # from GitHub's asset digest, when present
    sha512: str | None = None  # from another manifest, when present


@dataclass(frozen=True)
class Release:
    tag: str
    published: str
    assets: dict[str, Asset]

    @property
    def version(self) -> str:
        return self.tag[1:] if self.tag[:1] in "vV" else self.tag


def _open(url: str, accept: str | None = None):
    headers = {"User-Agent": UA}
    if accept:
        headers["Accept"] = accept
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(API):
        headers["Authorization"] = f"Bearer {token}"
    last: Exception | None = None
    for attempt in range(3):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                raise UpstreamError(f"GET {url}: HTTP {exc.code}") from exc
            last = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
        time.sleep(2**attempt)
    raise UpstreamError(f"GET {url}: {last}")


def _release_from(data: dict) -> Release:
    assets: dict[str, Asset] = {}
    for item in data.get("assets", []):
        digest = item.get("digest") or ""
        assets[item["name"]] = Asset(
            name=item["name"],
            url=item["browser_download_url"],
            size=int(item.get("size", 0)),
            sha256=digest.split(":", 1)[1] if digest.startswith("sha256:") else None,
        )
    return Release(tag=data["tag_name"], published=data.get("published_at", ""), assets=assets)


def pick_release(releases: list[dict], pattern: str) -> dict:
    """The newest stable release whose tag matches ``pattern`` (an fnmatch glob).

    A project that publishes more than one kind of release (a server tag and a
    client tag, say) cannot use ``/releases/latest``: that returns whichever was
    published last, which is not necessarily the line a recipe packages.
    """
    stable = [r for r in releases if not r.get("draft") and not r.get("prerelease")]
    hits = [r for r in stable if fnmatch.fnmatchcase(r.get("tag_name", ""), pattern)]
    if not hits:
        raise UpstreamError(f"no release tag matches {pattern!r} (saw {[r.get('tag_name') for r in stable][:10]})")
    hits.sort(key=lambda r: r.get("published_at") or "", reverse=True)
    return hits[0]


def latest_release(repo: str, tag: str = "") -> Release:
    """Newest stable release, or the newest whose tag matches ``tag``.

    With no pattern this is GitHub's own ``/releases/latest`` (drafts and
    prereleases excluded). With a pattern it lists the releases and picks the
    newest match, so a recipe can follow one line of tags in a repository that
    publishes several.
    """
    if tag:
        with _open(f"{API}/repos/{repo}/releases?per_page=100", "application/vnd.github+json") as resp:
            return _release_from(pick_release(json.load(resp), tag))
    with _open(f"{API}/repos/{repo}/releases/latest", "application/vnd.github+json") as resp:
        data = json.load(resp)
    return _release_from(data)


def release_for(recipe) -> Release:
    """Resolve the newest release for a recipe, whatever its source type is."""
    if recipe.source_type == "proton":
        return proton_release(recipe.manifest_url, recipe.channel)
    if recipe.source_type == "github-release":
        return latest_release(recipe.repo, recipe.tag)
    raise UpstreamError(f"{recipe.name}: unsupported source type {recipe.source_type!r}")


def proton_release(url: str, channel: str = "Stable") -> Release:
    """Newest release in ``channel`` from Proton's desktop ``version.json`` manifest.

    The manifest is what the app itself polls for updates: ``Releases`` holds one
    object per version with a ``CategoryName`` (Stable, EarlyAccess, Alpha), a
    ``Version``, a ``ReleaseDate`` and a ``File`` list with the artifact URL and
    its SHA-512 checksum. Assets are keyed by the file name in the URL.
    """
    with _open(url, "application/json") as resp:
        data = json.load(resp)
    releases = [
        r for r in data.get("Releases", [])
        if isinstance(r, dict) and r.get("CategoryName") == channel and r.get("Version")
    ]
    if not releases:
        seen = sorted({str(r.get("CategoryName")) for r in data.get("Releases", []) if isinstance(r, dict)})
        raise UpstreamError(f"{url}: no {channel!r} release in version manifest (saw {seen})")
    chosen = max(releases, key=lambda r: debversion.sort_key(str(r["Version"])))
    assets: dict[str, Asset] = {}
    for item in chosen.get("File", []):
        file_url = str(item.get("Url") or "")
        if not file_url:
            continue
        name = urllib.parse.urlparse(file_url).path.rsplit("/", 1)[-1]
        if not name:
            name = str(item.get("Identifier") or "")
        if not name:
            raise UpstreamError(f"{url}: release {chosen['Version']} has a file without a URL or identifier")
        assets[name] = Asset(
            name=name,
            url=file_url,
            size=0,
            sha256=None,
            sha512=str(item.get("Sha512CheckSum") or "") or None,
        )
    published = str(chosen.get("ReleaseDate") or "")
    if published and "T" not in published:
        published += "T00:00:00Z"
    return Release(tag=str(chosen["Version"]), published=published, assets=assets)


def find_asset(release: Release, pattern: str) -> Asset:
    """The one asset whose name matches ``pattern`` (a name or an fnmatch glob)."""
    if pattern in release.assets:
        return release.assets[pattern]
    hits = [a for n, a in release.assets.items() if fnmatch.fnmatchcase(n, pattern)]
    if not hits:
        # Naming what the release does ship is the whole diagnosis of a drift.
        have = ", ".join(sorted(release.assets)[:8]) or "no assets at all"
        raise NoMatchingAsset(f"release {release.tag} ships nothing matching {pattern!r}; it has: {have}")
    if len(hits) > 1:
        names = ", ".join(sorted(a.name for a in hits))
        raise UpstreamError(f"release {release.tag}: {pattern!r} matched {len(hits)} assets ({names})")
    return hits[0]


def _hash_file(path: Path, algorithm: str) -> str:
    h = hashlib.new(algorithm)
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    return _hash_file(path, "sha256")


def download(asset: Asset, dest: Path) -> str:
    """Download ``asset`` to ``dest`` and verify any checksum it carries. Returns the SHA-256."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with _open(asset.url) as resp, dest.open("wb") as out:
        while chunk := resp.read(1 << 20):
            out.write(chunk)
    got = sha256_file(dest)
    if asset.sha256 and got != asset.sha256.lower():
        dest.unlink(missing_ok=True)
        raise UpstreamError(f"{asset.name}: sha256 mismatch (expected {asset.sha256}, got {got})")
    if asset.sha512:
        got512 = _hash_file(dest, "sha512")
        if got512 != asset.sha512.lower():
            dest.unlink(missing_ok=True)
            raise UpstreamError(f"{asset.name}: sha512 mismatch (expected {asset.sha512}, got {got512})")
    return got


def fetch_text(url: str) -> str:
    with _open(url) as resp:
        return resp.read().decode("utf-8", "replace")
