#!/usr/bin/env python3
"""
Blender Bisect Tool
Scans for all Blender versions and binary-searches for the version that introduced an issue.
"""

import platform
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

VERSIONS_DIR = Path(__file__).parent
_version_info_cache = {}


# ---------------------------------------------------------------------------
# Discovery & sorting
# ---------------------------------------------------------------------------

def find_blender_exes():
    _system = platform.system()
    if _system == "Windows":
        # {major.minor}/{version-folder}/blender.exe
        pattern = "*/*/blender.exe"
    elif _system == "Darwin":
        # {major.minor}/{version-folder}/Blender.app/Contents/MacOS/Blender
        pattern = "*/*/Blender.app/Contents/MacOS/Blender"
    else:  # Linux
        # {major.minor}/{version-folder}/blender  (filter dirs out below)
        pattern = "*/*/blender"

    exes = [p for p in VERSIONS_DIR.glob(pattern) if p.is_file()]
    if not exes:
        print(f"No Blender executables found (pattern: {pattern})")
        sys.exit(1)
    exes.sort(key=version_sort_key)
    return exes


def version_sort_key(exe_path):
    """Return a tuple that sorts versions chronologically oldest→newest.

    Walks path parts from right to left so it works regardless of how deep
    the executable sits (2 levels for Windows/Linux, 5 for macOS .app).
    """
    for part in reversed(exe_path.parts):
        m = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?([a-z]?)', part)
        if m:
            major  = int(m.group(1))
            minor  = int(m.group(2))
            patch  = int(m.group(3)) if m.group(3) else 0
            # letter suffix (e.g. "a" in 2.81a) means hotfix *after* the base release
            suffix = ord(m.group(4)) - ord('a') + 1 if m.group(4) else 0
            return (major, minor, patch, suffix)
    return (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# Version info
# ---------------------------------------------------------------------------

def get_version_info(exe_path):
    """Run blender --version, parse output, return a compact formatted string."""
    key = str(exe_path)
    if key in _version_info_cache:
        return _version_info_cache[key]

    try:
        result = subprocess.run(
            [str(exe_path), "--version"],
            capture_output=True, text=True, timeout=30
        )
        out = result.stdout + result.stderr  # some versions write to stderr
    except Exception as e:
        info = f"(unknown – {e})"
        _version_info_cache[key] = info
        return info

    def extract(pattern):
        m = re.search(pattern, out)
        return m.group(1).strip() if m else "?"

    version     = extract(r'Blender\s+(\S+)')
    branch      = extract(r'build branch:\s*(\S+)')
    commit_date = extract(r'build commit date:\s*(\S+)')
    commit_time = extract(r'build commit time:\s*(\S+)')
    build_hash  = extract(r'build hash:\s*(\S+)')

    info = f"{version}, branch: {branch}, commit date: {commit_date} {commit_time}, hash: {build_hash}"
    _version_info_cache[key] = info
    return info


# ---------------------------------------------------------------------------
# UI helpers
# ---------------------------------------------------------------------------

def banner(text, width=62):
    print("\n" + "─" * width)
    print(f"  {text}")
    print("─" * width)


def launch_and_test(exe_path, label, index, total):
    """Get version info, launch Blender, wait for close, ask about the issue.
    Returns True = issue present, False = issue absent, None = skip."""
    version_info = get_version_info(exe_path)

    banner(f"{label}  [{index}/{total}]")
    print(f"  Version : {version_info}")
    print(f"  Path    : {exe_path}")
    print()
    input("  Press Enter to launch Blender…")

    proc = subprocess.Popen([str(exe_path)])
    print("  Blender is running – reproduce the issue, then close it.")
    proc.wait()
    print("  Blender closed.")
    print()

    while True:
        raw = input("  Is the issue present? [y / n / skip]: ").strip().lower()
        if raw in ("y", "yes"):
            return True, version_info
        if raw in ("n", "no"):
            return False, version_info
        if raw in ("s", "skip"):
            return None, version_info
        print("  Please enter y, n, or skip.")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def write_log(log_path, issue_name, results, last_good=None, first_broken=None):
    """Write (or overwrite) the log file. Call after every test so partial
    results are preserved if the user quits early."""
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("Blender Bisect Log\n")
        f.write(f"Issue  : {issue_name}\n")
        f.write(f"Date   : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write("=" * 62 + "\n\n")

        if last_good or first_broken:
            f.write("RESULT SUMMARY\n")
            f.write("─" * 40 + "\n")
            if last_good:
                f.write(f"  Last  GOOD version : {last_good}\n")
            if first_broken:
                f.write(f"  First BAD  version : {first_broken}\n")
            f.write("\n")

        f.write("TEST RESULTS  (oldest → newest)\n")
        f.write("─" * 40 + "\n")
        # Sort results: good versions first would be confusing; keep insertion order
        # but mark them clearly.
        for version_info, status in results:
            tag = {True: "BAD ", False: "GOOD", None: "SKIP"}[status]
            f.write(f"  [{tag}]  {version_info}\n")
        f.write("\n")


# ---------------------------------------------------------------------------
# Main bisect logic
# ---------------------------------------------------------------------------

def main():
    print()
    print("╔══════════════════════════════════════════════════════════╗")
    print("║              Blender Bisect Tool                        ║")
    print("╚══════════════════════════════════════════════════════════╝")

    print("\nScanning for Blender installations…")
    exes = find_blender_exes()
    total = len(exes)
    print(f"Found {total} versions  (oldest: index 0, newest: index {total-1})\n")

    issue_name = input("Issue name / description: ").strip() or "unnamed_issue"
    safe_name  = re.sub(r'[^\w\-]', '_', issue_name)
    log_path   = VERSIONS_DIR / f"{safe_name}_bisect.log"
    print(f"Log file: {log_path}\n")

    results = []   # list of (version_info, True/False/None)

    # ── Step 1: test the NEWEST version ────────────────────────────────────
    hi = total - 1
    status, vi = launch_and_test(exes[hi], "NEWEST VERSION", hi + 1, total)
    results.append((vi, status))
    write_log(log_path, issue_name, results)

    if status is None:
        print("\nNewest version skipped – cannot bisect. Exiting.")
        return

    if not status:
        print("\nIssue is NOT present in the newest version.")
        print("Nothing to bisect – the issue may already be fixed or never existed.")
        write_log(log_path, issue_name, results)
        return

    # Newest is broken. ──────────────────────────────────────────────────────

    # ── Step 2: test the OLDEST version ────────────────────────────────────
    lo = 0
    status, vi = launch_and_test(exes[lo], "OLDEST VERSION", lo + 1, total)
    results.append((vi, status))
    write_log(log_path, issue_name, results)

    if status is None:
        print("\nOldest version skipped – cannot establish a baseline. Exiting.")
        return

    if status:
        print("\nIssue is present even in the OLDEST version.")
        print("Cannot narrow down the introduction point.")
        write_log(log_path, issue_name, results, first_broken=vi)
        return

    # Oldest is good, newest is bad: classic bisect. ─────────────────────────

    print(f"\nBisecting between index {lo} (GOOD) and index {hi} (BAD)…")
    print(f"This will take at most {(hi - lo - 1).bit_length()} more test(s).\n")

    last_good_info    = _version_info_cache.get(str(exes[lo]), "?")
    first_broken_info = _version_info_cache.get(str(exes[hi]), "?")

    while hi - lo > 1:
        mid = (lo + hi) // 2
        remaining_steps = (hi - lo - 1).bit_length()

        status, vi = launch_and_test(
            exes[mid],
            f"MID-POINT  (≤{remaining_steps} step(s) remaining)",
            mid + 1,
            total,
        )

        if status is None:
            print("  Skipped – trying the next version up.")
            # Nudge mid upward to avoid an infinite loop on a permanently skipped version
            mid += 1
            if mid >= hi:
                print("  No more versions to try in this range.")
                break
            results.append((vi, status))
            write_log(log_path, issue_name, results, last_good_info, first_broken_info)
            continue

        results.append((vi, status))

        if status:          # mid is bad → new upper bound
            hi = mid
            first_broken_info = vi
        else:               # mid is good → new lower bound
            lo = mid
            last_good_info = vi

        write_log(log_path, issue_name, results, last_good_info, first_broken_info)
        print(f"  Range now: index {lo} (GOOD) → index {hi} (BAD)\n")

    # ── Final result ────────────────────────────────────────────────────────
    banner("BISECT COMPLETE")
    print(f"  Last  GOOD version : {last_good_info}")
    print(f"  First BAD  version : {first_broken_info}")
    print()

    write_log(log_path, issue_name, results, last_good_info, first_broken_info)
    print(f"Full log written to:\n  {log_path}\n")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\nInterrupted by user.")
