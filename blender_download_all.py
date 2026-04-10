#!/usr/bin/env python3
"""
Download every Blender 2.80+ Windows x64 zip, extract with 7z into
major-version subfolders, create a 'portable' folder in each, then
send the zips to the Recycle Bin.

Folder layout:
  C:\\Users\\jazza\\Documents\\Blender\\Versions\\
    2.80/
      blender-2.80-windows64/        portable/
    2.83/
      blender-2.83.0-windows64/      portable/
      blender-2.83.14-windows-x64/   portable/   ← naming changes at .14
      ...
    2.93/
      blender-2.93.0-windows-x64/   portable/
      ...
    3.6/
      blender-3.6.0-windows-x64/    portable/
      ...
    4.2/
      blender-4.2.0-windows-x64/    portable/
      ...
    5.1/
      blender-5.1.0-windows-x64/    portable/

Naming conventions on the release server:
  2.80–2.82   blender-{X.Y}{letter?}-windows64.zip     (no patch number)
  2.83.0–.13  blender-{X.Y.Z}-windows64.zip
  2.83.14+    blender-{X.Y.Z}-windows-x64.zip          (hyphenated suffix)
  2.93–5.x    blender-{X.Y.Z}-windows-x64.zip

Requirements (auto-installed if missing):
    send2trash

External tools required in PATH:
    aria2c, 7z
"""

import json
import re
import sys
import subprocess
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# ---------------------------------------------------------------------------
# URLs — loaded from versions.json
# ---------------------------------------------------------------------------
#
# versions.json entries support two patch formats:
#
#   "patches": ["", "a", 0, 2]   — explicit list; "" = no patch, "a" = letter
#                                   suffix, int = numeric patch
#   "range": [start, end]         — equivalent to range(start, end)
#   "exclude": [11, 13]           — patch numbers to skip (used with "range")
#
# Both can be combined: "range" + "exclude" = range minus those patches.
#

_BASE = "https://download.blender.org/release"
_VERSIONS_JSON = Path(__file__).parent / "versions.json"


def _load_urls(json_path: Path) -> list[str]:
    defs = json.loads(json_path.read_text(encoding="utf-8"))
    urls = []
    for entry in defs:
        version = entry["version"]
        suffix  = entry["suffix"]
        if "patches" in entry:
            patches = entry["patches"]
        else:
            start, end = entry["range"]
            excluded   = set(entry.get("exclude", []))
            patches    = [p for p in range(start, end) if p not in excluded]
        folder = f"Blender{version}"
        for p in patches:
            if p == "":
                name = f"blender-{version}-{suffix}.zip"
            elif isinstance(p, str):      # letter suffix like "a"
                name = f"blender-{version}{p}-{suffix}.zip"
            else:                          # numeric patch
                name = f"blender-{version}.{p}-{suffix}.zip"
            urls.append(f"{_BASE}/{folder}/{name}")
    return urls


URLS = _load_urls(_VERSIONS_JSON)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

ROOT_DIR = Path(__file__).parent
CONCURRENCY = 16

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _check_tool(name: str):
    if shutil.which(name) is None:
        sys.exit(f"ERROR: '{name}' not found in PATH. Please install it and try again.")


def _ensure_deps():
    try:
        import send2trash  # noqa: F401
    except ImportError:
        print("Installing send2trash …")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "send2trash"],
            check=True, capture_output=True,
        )


def _major_version(filename: str) -> str:
    """'blender-4.2.10-windows-x64.zip' → '4.2', 'blender-2.80-windows64.zip' → '2.80'"""
    m = re.search(r"blender-(\d+\.\d+)", filename)
    if not m:
        raise ValueError(f"Cannot parse major version from: {filename}")
    return m.group(1)


def _version_subdir(filename: str) -> Path:
    """Return the major-version subfolder path for this zip, creating it if needed."""
    d = ROOT_DIR / _major_version(filename)
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# Step 1 – Download with aria2c (one batch, CONCURRENCY simultaneous)
# ---------------------------------------------------------------------------

def download_all(urls: list[str]) -> list[tuple[Path, Path]]:
    """
    Download all zips into their major-version subfolders.
    Returns list of (zip_path, extract_dir) for every zip present on disk.
    """
    ROOT_DIR.mkdir(parents=True, exist_ok=True)

    url_to_dest: dict[str, Path] = {}
    for url in urls:
        fname = url.rsplit("/", 1)[-1]
        url_to_dest[url] = _version_subdir(fname) / fname

    pending = {url: dest for url, dest in url_to_dest.items() if not dest.exists()}
    skipped = len(urls) - len(pending)
    if skipped:
        print(f"  Skipping {skipped} already-downloaded zip(s).")

    if pending:
        input_file = ROOT_DIR / "_aria2c_input.txt"
        lines: list[str] = []
        for url, dest in pending.items():
            lines.append(url)
            lines.append(f"  out={dest.name}")
            lines.append(f"  dir={dest.parent}")
            lines.append("")
        input_file.write_text("\n".join(lines), encoding="utf-8")

        print(f"  Downloading {len(pending)} zip(s) with aria2c …")
        try:
            result = subprocess.run(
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
                ],
            )
            if result.returncode != 0:
                print(f"  WARNING: aria2c exited with code {result.returncode} — "
                      f"some downloads may have failed. Re-run to retry missing zips.")
        finally:
            input_file.unlink(missing_ok=True)
    else:
        print("  All zips already present — skipping download step.")

    results = []
    for url, dest in url_to_dest.items():
        if dest.exists():
            results.append((dest, dest.parent))
        else:
            print(f"  WARNING: expected file not on disk after download: {dest.name}")
    return results


# ---------------------------------------------------------------------------
# Step 2 – Extract with 7z (CONCURRENCY simultaneous)
# ---------------------------------------------------------------------------

def _extract_one(zip_path: Path, out_dir: Path) -> bool:
    stem   = zip_path.stem       # e.g. blender-4.2.10-windows-x64
    target = out_dir / stem

    if target.exists() and any(target.iterdir()):
        (target / "portable").mkdir(exist_ok=True)
        print(f"  Skip (exists): {stem}")
        return True

    print(f"  Extracting: {zip_path.name}")
    result = subprocess.run(
        ["7z", "x", str(zip_path), f"-o{out_dir}", "-y"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"  ERROR extracting {zip_path.name}:\n{result.stderr.strip()}")
        return False

    # Confirm folder; fall back to newest blender-* dir if stem didn't match exactly
    if not target.exists():
        candidates = sorted(
            (d for d in out_dir.iterdir()
             if d.is_dir() and d.name.lower().startswith("blender")),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            target = candidates[0]
        else:
            print(f"  WARNING: extracted folder not found for {zip_path.name}")
            return True

    (target / "portable").mkdir(exist_ok=True)
    print(f"  portable/ → {target.name}")
    return True


def extract_all(zip_infos: list[tuple[Path, Path]]):
    print(f"\n[2/3] Extracting {len(zip_infos)} zip(s)  ({CONCURRENCY} concurrent) …")
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        futures = {pool.submit(_extract_one, zp, od): zp for zp, od in zip_infos}
        for fut in as_completed(futures):
            zp = futures[fut]
            try:
                fut.result()
            except Exception as exc:
                print(f"  EXCEPTION on {zp.name}: {exc}")


# ---------------------------------------------------------------------------
# Step 3 – Recycle zips
# ---------------------------------------------------------------------------

def recycle_zips(zip_infos: list[tuple[Path, Path]]):
    from send2trash import send2trash

    zips = [zp for zp, _ in zip_infos if zp.exists()]
    print(f"\n[3/3] Sending {len(zips)} zip(s) to Recycle Bin …")
    for zp in zips:
        send2trash(str(zp))
        print(f"  Recycled: {zp.name}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    _ensure_deps()
    _check_tool("aria2c")
    _check_tool("7z")

    print("=" * 60)
    print("  Blender bulk downloader / extractor")
    print(f"  Root:    {ROOT_DIR}")
    print(f"  Zips:    {len(URLS)}")
    print(f"  Threads: {CONCURRENCY}")
    print("=" * 60)

    print(f"\n[1/3] Downloading …")
    zip_infos = download_all(URLS)

    extract_all(zip_infos)
    recycle_zips(zip_infos)

    print("\n✓ All done.")


if __name__ == "__main__":
    main()
