#!/usr/bin/env python3
"""
Blender bulk downloader.

Discovers all releases from download.blender.org, caches metadata
(URLs + SHA-256 hashes) to versions.json, then downloads, verifies,
and extracts selected builds.

First run (or --refresh): scrapes the Blender release server.
Subsequent runs: reads the cached versions.json.

Usage
-----
  # Discover/refresh cache, download default (Windows x64 zip):
  python blender_download_all.py --refresh

  # Use existing cache (default platform/arch/format):
  python blender_download_all.py

  # Different platform:
  python blender_download_all.py --platform linux --arch x64 --ext tar.xz

  # Re-discover, only 3.0+, macOS arm64:
  python blender_download_all.py --refresh --min-version 3.0 --platform macos --arch arm64 --ext dmg

Requirements (auto-installed if missing): send2trash
External tools required in PATH:          aria2c, 7z
"""

import argparse
import hashlib
import json
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).parent
CACHE_FILE = ROOT_DIR / "versions.json"
ERAS_FILE = ROOT_DIR / "blender_eras.json"
BASE_URL = "https://download.blender.org/release"
CONCURRENCY = 16

DEFAULT_MIN_VERSION = (4, 0)
DEFAULT_PLATFORM = "windows"
DEFAULT_ARCH = "x64"
DEFAULT_EXT = "zip"


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def _hrefs(html: str) -> list[str]:
    """Extract href values, skipping parent-dir / query / anchor links."""
    return [
        h for h in re.findall(r'href="([^"]+)"', html) if not h.startswith(("../", "/", "?", "#"))
    ]


# ---------------------------------------------------------------------------
# Era + platform classification
# ---------------------------------------------------------------------------


def _get_era(major: int, minor: int, eras: list) -> dict | None:
    for era in eras:
        lo = tuple(era["version_range"][0])
        hi = era["version_range"][1]
        if (major, minor) >= lo and (hi is None or (major, minor) < tuple(hi)):
            return era
    return None


def _classify(filename: str, patterns: list) -> dict | None:
    """Return the first platform_pattern entry whose regex matches filename."""
    for p in patterns:
        if re.search(p["regex"], filename):
            return p
    return None


# ---------------------------------------------------------------------------
# SHA-256
# ---------------------------------------------------------------------------


def _fetch_sha256_map(url: str) -> dict[str, str]:
    """Fetch a .sha256 file; return {filename: hexdigest}."""
    try:
        text = _fetch(url)
    except Exception:
        return {}
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            out[parts[1].strip()] = parts[0].strip().lower()
    return out


def verify_sha256(path: Path, expected: str) -> bool:
    if not expected:
        return True  # no hash on record — skip silently
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    actual = h.hexdigest()
    if actual != expected:
        print(f"    SHA-256 MISMATCH on {path.name}")
        print(f"      expected : {expected}")
        print(f"      got      : {actual}")
        return False
    return True


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _discover_folder(folder: str, era: dict, platform_patterns: list) -> list[dict]:
    """Scrape one BlenderX.Y/ listing; return artifact dicts."""
    try:
        html = _fetch(f"{BASE_URL}/{folder}/")
    except Exception as e:
        print(f"  WARNING: cannot fetch {folder}/: {e}")
        return []

    release_re = re.compile(era["release_regex"])
    files = [h for h in _hrefs(html) if release_re.match(h)]
    if not files:
        return []

    m = re.match(r"Blender(\d+)\.(\d+)$", folder)
    major, minor = (int(m.group(1)), int(m.group(2))) if m else (0, 0)

    sha_cache: dict[str, dict] = {}

    def get_hash(fname: str) -> str:
        tpl = era["hash_file"]
        if era["hash_source"] == "folder":
            hash_fname = tpl.format(major=major, minor=minor)
        else:  # "patch" — extract version from artifact filename
            pm = re.match(r"^blender-(\d+\.\d+(?:\.\d+)?[a-z]?)-", fname)
            patch = pm.group(1) if pm else ""
            hash_fname = tpl.format(patch=patch)
        if hash_fname not in sha_cache:
            sha_cache[hash_fname] = _fetch_sha256_map(f"{BASE_URL}/{folder}/{hash_fname}")
        return sha_cache[hash_fname].get(fname, "")

    artifacts = []
    for fname in files:
        info = _classify(fname, platform_patterns)
        if info is None:
            continue
        artifacts.append(
            {
                "filename": fname,
                "url": f"{BASE_URL}/{folder}/{fname}",
                "platform": info["platform"],
                "arch": info["arch"],
                "ext": info["ext"],
                "sha256": get_hash(fname),
            }
        )
    return artifacts


def discover_releases(min_version: tuple) -> list[dict]:
    cfg = json.loads(ERAS_FILE.read_text(encoding="utf-8"))
    eras = cfg["eras"]
    patterns = cfg["platform_patterns"]

    print("  Fetching release index…")
    root_html = _fetch(f"{BASE_URL}/")

    folder_eras: list[tuple] = []
    for m in re.finditer(r'href="Blender(\d+)\.(\d+)/"', root_html):
        major, minor = int(m.group(1)), int(m.group(2))
        if (major, minor) < min_version:
            continue
        folder = f"Blender{major}.{minor}"
        era = _get_era(major, minor, eras)
        if era is None:
            print(f"  WARNING: no era config for {folder} — skipping")
            continue
        folder_eras.append((major, minor, folder, era))

    folder_eras.sort()
    print(f"  Scraping {len(folder_eras)} version folder(s) ({CONCURRENCY} parallel)…")

    # Submit all folder fetches; keep results in sorted order
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        futures = [
            (pool.submit(_discover_folder, f, e, patterns), ma, mi, f)
            for ma, mi, f, e in folder_eras
        ]

    releases = []
    for fut, major, minor, folder in futures:
        try:
            artifacts = fut.result()
        except Exception as e:
            print(f"  ERROR on {folder}: {e}")
            continue

        # Group artifacts by their version string (e.g. "3.0.0", "2.80", "2.81a")
        by_ver: dict[str, list] = {}
        for art in artifacts:
            vm = re.match(r"^blender-(\S+?)-(?:windows|linux|mac)", art["filename"])
            ver = vm.group(1) if vm else "?"
            by_ver.setdefault(ver, []).append(art)

        def _ver_key(v: str):
            m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?([a-z]?)", v)
            if not m:
                return (0, 0, 0, 0)
            return (
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3) or 0),
                ord(m.group(4)) - ord("a") + 1 if m.group(4) else 0,
            )

        for ver in sorted(by_ver, key=_ver_key):
            releases.append({"version": ver, "folder": folder, "artifacts": by_ver[ver]})

    return releases


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def refresh_cache(min_version: tuple = DEFAULT_MIN_VERSION) -> list:
    releases = discover_releases(min_version)
    cache = {
        "_fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "_base_url": BASE_URL,
        "_min_version": list(min_version),
        "releases": releases,
    }
    CACHE_FILE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    total_artifacts = sum(len(r["artifacts"]) for r in releases)
    print(f"  Cached {len(releases)} releases / {total_artifacts} artifacts → {CACHE_FILE.name}")
    return releases


def load_cache() -> list:
    if not CACHE_FILE.exists():
        sys.exit("No versions.json found. Run with --refresh to discover releases.")
    return json.loads(CACHE_FILE.read_text(encoding="utf-8"))["releases"]


def normalize_extracted_folders(artifacts: list):
    """Rename extracted folders whose internal name differs from the expected stem.

    Only renames when the version string appears in the folder name — safe to
    match unambiguously. Folders like 'blender-windows64' (no version in name)
    are left alone; those zips will be re-downloaded and correctly renamed on
    the next run.
    """
    renamed = 0
    for art in artifacts:
        if art["ext"] not in EXTRACTABLE:
            continue
        name = art["filename"]
        for suffix in (".tar.xz", ".tar.bz2", ".zip", ".dmg"):
            if name.endswith(suffix):
                stem = name[: -len(suffix)]
                break
        else:
            continue
        dest_dir = ROOT_DIR / _major_minor(name)
        if not dest_dir.exists():
            continue
        target = dest_dir / stem
        if target.exists():
            continue
        ver_m = re.search(r"blender-(\d+\.\d+(?:\.\d+)?[a-z]?)-", name)
        if not ver_m:
            continue
        ver = ver_m.group(1)
        for d in dest_dir.iterdir():
            if d.is_dir() and ver in d.name and d != target:
                print(f"  Normalising: {d.name} → {stem}")
                d.rename(target)
                renamed += 1
                break
    if renamed:
        print(f"  Renamed {renamed} folder(s) to match expected stems.")


def filter_by_min_version(releases: list, min_version: tuple) -> list:
    result = []
    for rel in releases:
        parts = rel["version"].split(".")
        try:
            ver = tuple(int(x) for x in parts[:2])
        except ValueError:
            ver = (0, 0)
        if ver >= min_version:
            result.append(rel)
    return result


def filter_artifacts(releases: list, plat: str, arch: str, ext: str) -> list[dict]:
    result = []
    for rel in releases:
        for art in rel["artifacts"]:
            if art["platform"] == plat and art["arch"] == arch and art["ext"] == ext:
                result.append(art)
    return result


# ---------------------------------------------------------------------------
# Download (aria2c)
# ---------------------------------------------------------------------------


def _major_minor(filename: str) -> str:
    m = re.search(r"blender-(\d+\.\d+)", filename)
    return m.group(1) if m else "unknown"


def _dest_dir(filename: str) -> Path:
    d = ROOT_DIR / _major_minor(filename)
    d.mkdir(parents=True, exist_ok=True)
    return d


def download_all(artifacts: list) -> list[tuple]:
    """Download missing files; return (artifact, path) for files present on disk.

    Archives that were already extracted and recycled are silently skipped —
    the extracted folder is the source of truth, not the archive file.
    """
    pending: list[tuple] = []
    present: list[tuple] = []  # zip still on disk — include in verify/extract/recycle
    done: list[str] = []  # already extracted — nothing left to do

    for art in artifacts:
        dest_dir = _dest_dir(art["filename"])
        dest = dest_dir / art["filename"]

        if dest.exists():
            present.append((art, dest))
        elif art["ext"] in EXTRACTABLE:
            # Archive may have been extracted then recycled — check the extracted folder
            name = art["filename"]
            for suffix in (".tar.xz", ".tar.bz2", ".zip", ".dmg"):
                if name.endswith(suffix):
                    stem = name[: -len(suffix)]
                    break
            else:
                stem = Path(name).stem
            extracted = dest_dir / stem
            if extracted.exists() and any(extracted.iterdir()):
                done.append(name)
            else:
                pending.append((art, dest))
        else:
            pending.append((art, dest))

    if done:
        print(f"  Already extracted: {len(done)} archive(s) — skipping.")
    for art, dest in present:
        print(f"  Already on disk  : {art['filename']}")

    if pending:
        lines: list[str] = []
        for art, dest in pending:
            lines += [art["url"], f"  out={dest.name}", f"  dir={dest.parent}", ""]
        input_file = ROOT_DIR / "_aria2c_input.txt"
        input_file.write_text("\n".join(lines), encoding="utf-8")
        print(f"  Downloading {len(pending)} file(s) with aria2c…")
        try:
            subprocess.run(
                [
                    "aria2c",
                    f"--max-concurrent-downloads={CONCURRENCY}",
                    "--split=4",
                    "--max-connection-per-server=4",
                    "--continue=true",
                    "--auto-file-renaming=false",
                    "--console-log-level=warn",
                    "--max-tries=5",
                    "--retry-wait=4",
                    f"--input-file={input_file}",
                ]
            )
        finally:
            input_file.unlink(missing_ok=True)
    else:
        if not done and not present:
            print("  Nothing to download.")

    # Return only artifacts whose file is actually on disk (skip already-extracted zips)
    result = list(present)
    for art, dest in pending:
        if dest.exists():
            result.append((art, dest))
        else:
            print(f"  WARNING: expected file not on disk after download: {art['filename']}")
    return result


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def verify_all(downloaded: list) -> bool:
    ok_count = bad_count = skip_count = 0
    for art, path in downloaded:
        if not path.exists():
            print(f"  [MISS] {path.name}")
            bad_count += 1
            continue
        expected = art.get("sha256", "")
        if not expected:
            print(f"  [----] {path.name}  (no hash on record)")
            skip_count += 1
            continue
        if verify_sha256(path, expected):
            print(f"  [ OK ] {path.name}")
            ok_count += 1
        else:
            bad_count += 1

    print(f"  {ok_count} OK, {bad_count} bad/missing, {skip_count} skipped (no hash)")
    if bad_count:
        print("  WARNING: re-run to retry failed downloads, or delete and re-download manually.")
    return bad_count == 0


# ---------------------------------------------------------------------------
# Extract (7z — zip, tar.xz, tar.bz2; dmg skipped on Windows)
# ---------------------------------------------------------------------------

EXTRACTABLE = {"zip", "tar.xz", "tar.bz2", "dmg"}


def _7z(args: list, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["7z"] + args, capture_output=True, text=True, **kwargs)


def _find_extracted(out_dir: Path, mtime_after: float) -> Path | None:
    """Return the newest blender-* dir created after mtime_after, or None."""
    candidates = sorted(
        (
            d
            for d in out_dir.iterdir()
            if d.is_dir()
            and d.name.lower().startswith("blender")
            and d.stat().st_mtime >= mtime_after
        ),
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _extract_dmg(path: Path, out_dir: Path, stem: str) -> bool:
    """Mount a DMG with hdiutil, copy Blender.app into out_dir/stem/. macOS only."""
    r = subprocess.run(
        ["hdiutil", "attach", str(path), "-nobrowse", "-readonly", "-plist"],
        capture_output=True,
    )
    if r.returncode != 0:
        print(f"  ERROR mounting {path.name}: {r.stderr.decode().strip()}")
        return False

    mpoint = None
    try:
        plist = plistlib.loads(r.stdout)
        mpoint = next(
            (
                Path(e["mount-point"])
                for e in plist.get("system-entities", [])
                if "mount-point" in e
            ),
            None,
        )
    except Exception as e:
        print(f"  ERROR parsing hdiutil output: {e}")

    if not mpoint:
        # Always detach even if parsing failed — mount is still live
        subprocess.run(["hdiutil", "detach", r.stdout.decode()[:50]], capture_output=True)
        print(f"  ERROR: no mount point found for {path.name}")
        return False

    try:
        apps = list(mpoint.glob("*.app"))
        if not apps:
            print(f"  ERROR: no .app found in {mpoint}")
            return False
        target = out_dir / stem
        target.mkdir(parents=True, exist_ok=True)
        dest_app = target / apps[0].name
        print(f"  Copying {apps[0].name} → {stem}/")
        shutil.copytree(str(apps[0]), str(dest_app), symlinks=True)
        return True
    finally:
        subprocess.run(["hdiutil", "detach", str(mpoint)], capture_output=True)


def _extract_one(path: Path, out_dir: Path, ext: str) -> bool:
    # Derive expected folder name: strip all archive suffixes
    name = path.name
    for suffix in (".tar.xz", ".tar.bz2", ".zip", ".dmg"):
        if name.endswith(suffix):
            stem = name[: -len(suffix)]
            break
    else:
        stem = path.stem

    target = out_dir / stem
    if target.exists() and any(target.iterdir()):
        (target / "portable").mkdir(exist_ok=True)
        print(f"  Skip (exists): {stem}")
        return True

    print(f"  Extracting: {path.name}")
    t0 = path.stat().st_mtime  # timestamp anchor for locating extracted dir

    if ext == "zip":
        r = _7z(["x", str(path), f"-o{out_dir}", "-y"])
        if r.returncode != 0:
            print(f"  ERROR: {r.stderr.strip()}")
            return False

    elif ext in ("tar.xz", "tar.bz2"):
        # Step 1: decompress → .tar in a temp subdir, then extract the tar
        tmp = out_dir / f"_tmp_{stem}"
        tmp.mkdir(exist_ok=True)
        r = _7z(["x", str(path), f"-o{tmp}", "-y"])
        if r.returncode != 0:
            print(f"  ERROR (decompress): {r.stderr.strip()}")
            shutil.rmtree(tmp, ignore_errors=True)
            return False
        tars = list(tmp.glob("*.tar"))
        if not tars:
            print(f"  ERROR: no .tar found after decompressing {path.name}")
            shutil.rmtree(tmp, ignore_errors=True)
            return False
        r = _7z(["x", str(tars[0]), f"-o{out_dir}", "-y"])
        shutil.rmtree(tmp, ignore_errors=True)
        if r.returncode != 0:
            print(f"  ERROR (untar): {r.stderr.strip()}")
            return False

    elif ext == "dmg":
        if platform.system() != "Darwin":
            print(f"  Skipping DMG (not macOS): {path.name}")
            return True
        return _extract_dmg(path, out_dir, stem)

    else:
        print(f"  Skipping unsupported format: {path.name}")
        return True

    if not (target.exists() and any(target.iterdir())):
        found = _find_extracted(out_dir, t0)
        if not found:
            print(f"  WARNING: extracted folder not found for {path.name}")
            return True
        # Rename mismatched internal folder to the expected stem so future
        # skip checks work (older zips package their folder under a different name).
        if found != target:
            print(f"  Renaming: {found.name} → {stem}")
            found.rename(target)

    (target / "portable").mkdir(exist_ok=True)
    return True


def extract_all(downloaded: list):
    extractable = [
        (art, path) for art, path in downloaded if path.exists() and art["ext"] in EXTRACTABLE
    ]
    if not extractable:
        print(f"\n[3/4] No archives to extract.")
        return
    print(f"\n[3/4] Extracting {len(extractable)} archive(s) ({CONCURRENCY} concurrent)…")
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        futures = {
            pool.submit(_extract_one, path, path.parent, art["ext"]): path
            for art, path in extractable
        }
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception as e:
                print(f"  EXCEPTION: {e}")


# ---------------------------------------------------------------------------
# Recycle
# ---------------------------------------------------------------------------


def recycle_archives(downloaded: list):
    from send2trash import send2trash

    is_macos = platform.system() == "Darwin"
    archives = [
        path
        for art, path in downloaded
        if path.exists()
        and art["ext"] in EXTRACTABLE
        and (
            art["ext"] != "dmg" or is_macos
        )  # only recycle DMGs on macOS (where they were extracted)
    ]
    print(f"\n[4/4] Recycling {len(archives)} archive(s)…")
    for path in archives:
        send2trash(str(path))
        print(f"  Recycled: {path.name}")


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------


def _check_tool(name: str):
    if shutil.which(name) is None:
        sys.exit(f"ERROR: '{name}' not found in PATH.")


def _ensure_deps():
    try:
        import send2trash  # noqa: F401
    except ImportError:
        print("Installing send2trash…")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "send2trash"],
            check=True,
            capture_output=True,
        )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser(description="Blender bulk downloader")
    ap.add_argument(
        "--refresh",
        action="store_true",
        help="Re-scrape download.blender.org and rebuild versions.json",
    )
    ap.add_argument(
        "--platform",
        default=DEFAULT_PLATFORM,
        help=f"Platform to download  (default: {DEFAULT_PLATFORM})",
    )
    ap.add_argument(
        "--arch", default=DEFAULT_ARCH, help=f"Architecture          (default: {DEFAULT_ARCH})"
    )
    ap.add_argument(
        "--ext", default=DEFAULT_EXT, help=f"File format/extension (default: {DEFAULT_EXT})"
    )
    ap.add_argument(
        "--min-version",
        default=".".join(str(x) for x in DEFAULT_MIN_VERSION),
        help=f"Minimum Blender version, e.g. 3.0  (default: {'.'.join(str(x) for x in DEFAULT_MIN_VERSION)})",
    )
    args = ap.parse_args()

    _ensure_deps()
    _check_tool("aria2c")
    _check_tool("7z")

    min_ver = tuple(int(x) for x in args.min_version.split("."))

    print("=" * 60)
    print("  Blender bulk downloader")
    print(f"  Filter   : {args.platform} / {args.arch} / .{args.ext}")
    print(f"  Root     : {ROOT_DIR}")
    print("=" * 60)

    if args.refresh or not CACHE_FILE.exists():
        if not args.refresh:
            print("\nNo versions.json found — running discovery automatically.")
        print(f"\n[0/4] Discovering releases (min version: {args.min_version})…")
        releases = refresh_cache(min_ver)
    else:
        releases = load_cache()

    releases = filter_by_min_version(releases, min_ver)

    artifacts = filter_artifacts(releases, args.platform, args.arch, args.ext)
    if not artifacts:
        sys.exit(
            f"No {args.platform}/{args.arch} .{args.ext} builds found in cache.\n"
            f"Try --refresh, or check available platforms/arches in versions.json."
        )

    normalize_extracted_folders(artifacts)

    print(f"\n[1/4] Downloading {len(artifacts)} file(s)…")
    downloaded = download_all(artifacts)

    print(f"\n[2/4] Verifying SHA-256 for {len(downloaded)} file(s)…")
    verify_all(downloaded)

    extract_all(downloaded)
    recycle_archives(downloaded)

    print("\n✓ Done.")


if __name__ == "__main__":
    main()
