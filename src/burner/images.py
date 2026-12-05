"""Image sources: local .img/.img.gz files and knulli GitHub releases.

The burner never rewrites the flashed image content itself (knulli images
carry device-specific bootloader blocks); image sources are only about
*obtaining* a byte-exact .img/.img.gz, with checksum validation when the
publisher provides one.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import ssl
import time
import urllib.request

RELEASES_API = "https://api.github.com/repos/knulli-cfw/knulli-linux/releases"
USER_AGENT = "knulli-burner/0.1"


def ssl_context():
    """TLS context carrying our own CA bundle, for every urlopen in the app.

    A frozen (PyInstaller) app has no system OpenSSL certificate paths — on
    macOS the python.org build does not even register them until its
    "Install Certificates" post-install step is run — so verification fails
    with CERTIFICATE_VERIFY_FAILED unless we ship a trust store. certifi's
    cacert.pem is bundled into the executable by PyInstaller's certifi hook;
    fall back to the platform defaults when certifi is absent (source runs).
    """
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()
DEFAULT_CACHE_DIR = os.path.expanduser("~/.knulli-burner/images")
# The release listing itself is cached on disk: GitHub's unauthenticated API
# rate-limits (HTTP 403) after ~60 calls/hour, so the app must fetch it at
# most once per run and reuse the cache from previous runs.
RELEASE_CACHE_PATH = os.path.join(DEFAULT_CACHE_DIR, "releases.json")
RELEASE_CACHE_TTL = 6 * 3600  # seconds


def open_image(path):
    """Return a readable binary stream for an .img or .img.gz."""
    if path.endswith(".gz"):
        return gzip.open(path, "rb")
    return open(path, "rb")


def sidecar_checksum(path):
    """If <path>.sha256 or <path>.md5 exists next to the image, return (algo, hex)."""
    for suffix, algo in ((".sha256", "sha256"), (".md5", "md5")):
        side = path + suffix
        if os.path.exists(side):
            with open(side) as fh:
                return algo, fh.read().strip().split()[0]
    return None


def check_stream(stream, algo, expected, chunk=1024 * 1024):
    h = hashlib.new(algo)
    while True:
        data = stream.read(chunk)
        if not data:
            break
        h.update(data)
    return h.hexdigest() == expected


def verify_file(path, algo, expected):
    with open(path, "rb") as fh:
        return check_stream(fh, algo, expected)


def classify_asset(name):
    """Parse a knulli asset name like `knulli-h700-rg40xx-v-scarab-20260511.img.gz`.

    Returns (chip, device, universal, codename, date). `universal` is True when
    the image is the single-image-per-chip style (no per-board slug in the
    name), which is the case for dev-preview H700 builds that need a board
    model pinned onto the card.
    """
    base = name[:-7] if name.endswith(".img.gz") else name[:-4] if name.endswith(".img") else name
    parts = base.split("-")
    if len(parts) < 2 or parts[0] != "knulli":
        return None, None, False, None, None
    chip = parts[1].lower()
    tail = parts[2:]
    date = tail[-1] if tail and tail[-1].isdigit() else None
    if date:
        tail = tail[:-1]
    # The codename is the last purely alphabetic token; anything numeric/hex
    # before the date is a build hash (e.g. knulli-h700-devel-608f2ee-20261201).
    codename = None
    idx = None
    for i in range(len(tail) - 1, -1, -1):
        if tail[i].isalpha():
            codename, idx = tail[i], i
            break
    device = "-".join(tail[:idx]) if idx is not None else "-".join(tail)
    universal = device in ("", "universal", "all")
    return chip, device or None, universal, codename, date


# Codenames used by non-public builds; everything else is a dated release.
INTERNAL_CHANNELS = {
    "beta": "Beta",
    "dev": "Dev Preview",
    "devel": "Dev Preview",
    "devpreview": "Dev Preview",
    "preview": "Dev Preview",
}


def release_type(name, relpath=""):
    """Classify an asset as a public stable release, a beta build or a dev preview.

    The codename in the file name wins; otherwise the folders the file lives
    in are consulted — a `beta_images/` directory marks everything inside it
    as beta even when the file itself carries a release codename.
    """
    _, _, _, codename, _ = classify_asset(name)
    code = (codename or "").lower()
    if code == "beta":
        return "beta"
    if code in INTERNAL_CHANNELS:
        return "development"
    for part in relpath.replace("\\", "/").split("/"):
        token = part.lower()
        if "beta" in token:
            return "beta"
        if "dev" in token or "preview" in token:
            return "development"
    return "stable"


def version_label(asset):
    """Human-friendly OS version label for an image asset."""
    code = (asset.get("codename") or "").lower()
    if code in INTERNAL_CHANNELS:
        return f"Knulli {INTERNAL_CHANNELS[code]} (Internal)"
    code_disp = (asset.get("codename") or asset.get("release") or "release").capitalize()
    date = asset.get("date") or asset.get("release") or ""
    return f"Knulli {code_disp} ({date})" if date else f"Knulli {code_disp}"



def _read_release_cache(cache_path):
    try:
        with open(cache_path) as fh:
            data = json.load(fh)
        return data.get("assets", []), float(data.get("fetched_at", 0))
    except (OSError, ValueError):
        return [], 0.0


def list_release_images(force=False, cache_path=None, max_age=RELEASE_CACHE_TTL):
    """Fetch knulli releases and list flashable .img/.img.gz assets.

    The listing is cached on disk (RELEASE_CACHE_PATH) and reused while fresh;
    re-fetching on every device selection would hammer the GitHub API and hit
    HTTP 403 rate limits. `force=True` (the GUI "Refresh release list" button)
    bypasses the age check. If the network call fails and a cache exists, the
    stale cache is served instead.

    Each entry: name, url, size, release, chip, device, universal, codename,
    date, sidecar ({"algo":..,"url":..} if a .sha256/.md5 asset exists).
    """
    cache_path = cache_path or RELEASE_CACHE_PATH
    cached, fetched_at = _read_release_cache(cache_path)
    if cached and not force and time.time() - fetched_at < max_age:
        return cached
    try:
        with urllib.request.urlopen(
            urllib.request.Request(RELEASES_API, headers={"User-Agent": USER_AGENT}),
            timeout=15, context=ssl_context(),
        ) as resp:
            releases = json.loads(resp.read())
    except OSError:
        if cached:
            return cached
        raise
    assets = []
    for rel in releases:
        names = {a["name"]: a for a in rel.get("assets", [])}
        for a in rel.get("assets", []):
            name = a["name"]
            if not (name.endswith(".img.gz") or name.endswith(".img")):
                continue
            chip, device, universal, codename, date = classify_asset(name)
            sidecar = None
            for suffix, algo in ((".sha256", "sha256"), (".md5", "md5")):
                side = names.get(name + suffix)
                if side:
                    sidecar = {"algo": algo, "url": side["browser_download_url"]}
                    break
            assets.append({
                "name": name,
                "url": a["browser_download_url"],
                "size": a["size"],
                "release": rel.get("tag_name") or rel.get("name", ""),
                "chip": chip,
                "device": device,
                "universal": universal,
                "codename": codename,
                "date": date,
                "sidecar": sidecar,
            })
    try:
        os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
        with open(cache_path, "w") as fh:
            json.dump({"fetched_at": time.time(), "assets": assets}, fh)
    except OSError:
        pass
    return assets


LOCAL_SCAN_MAX_DEPTH = 3


def local_images(directory, recursive=True):
    """Scan a directory for knulli images (with checksum sidecars if present).

    Subdirectories are scanned too by default: beta and dev builds live in
    their own folders under one root (e.g. knulli/images/{beta,dev}). The
    depth is capped so a stray mount point cannot make the scan run away.
    """
    out = []
    seen = set()

    def scan(base, depth):
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            return
        for entry in entries:
            path = os.path.join(base, entry)
            if os.path.isdir(path):
                if recursive and depth < LOCAL_SCAN_MAX_DEPTH \
                        and not entry.startswith("."):
                    scan(path, depth + 1)
                continue
            if not (entry.endswith(".img") or entry.endswith(".img.gz")):
                continue
            if not entry.startswith("knulli"):
                continue
            real = os.path.realpath(path)
            if real in seen:          # symlinked trees must not double-list
                continue
            seen.add(real)
            chip, device, universal, codename, date = classify_asset(entry)
            out.append({
                "name": entry,
                "relpath": os.path.relpath(os.path.abspath(path), root),
                "path": os.path.abspath(path),
                "size": os.path.getsize(path),
                "chip": chip,
                "device": device,
                "universal": universal,
                "codename": codename,
                "date": date,
                "sidecar": sidecar_checksum(path),
            })

    root = os.path.abspath(directory)
    if os.path.isdir(root):
        scan(root, 0)
    return out


class DownloadError(Exception):
    pass


def download_image(url, dest, expected=None, size_hint=None, progress=None):
    """Download `url` to `dest`, resuming a `dest.part` file if one exists.

    `expected` is an optional (algo, hex) checksum; when given, the digest is
    computed across the *whole* file (existing part + freshly downloaded bytes)
    and the download is aborted if it does not match. Returns (dest, bytes).
    """
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    part = dest + ".part"
    start = os.path.getsize(part) if os.path.exists(part) else 0
    if size_hint and start > size_hint:
        os.remove(part)
        start = 0

    hasher = hashlib.new(expected[0]) if expected else None
    if start and hasher:
        with open(part, "rb") as fh:
            while True:
                block = fh.read(1024 * 1024)
                if not block:
                    break
                hasher.update(block)

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    if start:
        req.add_header("Range", f"bytes={start}-")
    resp = urllib.request.urlopen(req, timeout=60, context=ssl_context())
    try:
        content_len = int(resp.headers.get("Content-Length") or 0)
        partial = resp.status == 206
        full_total = start + content_len if partial else content_len

        if not partial and start:
            # Server ignored the Range header: skip the bytes we already have.
            skipped = 0
            while skipped < start:
                block = resp.read(min(1024 * 1024, start - skipped))
                if not block:
                    break
                skipped += len(block)

        downloaded = start
        with open(part, "ab") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                if hasher:
                    hasher.update(chunk)
                downloaded += len(chunk)
                if progress:
                    progress(downloaded, full_total)
    finally:
        # Windows refuses to delete or replace a file whose handle is still open,
        # so the response must be closed before os.replace.
        resp.close()

    if expected and hasher.hexdigest() != expected[1]:
        os.remove(part)
        raise DownloadError(f"downloaded file does not match {expected[0]} checksum")
    if full_total and downloaded != full_total:
        raise DownloadError(f"incomplete download ({downloaded} of {full_total} bytes)")

    os.replace(part, dest)
    return dest, downloaded
