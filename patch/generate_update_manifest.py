#!/usr/bin/env python3
"""
Generates smarttube_luma.json for SmartTube's built-in OTA AppUpdateChecker,
preserving upstream changelogs while pointing APK download URLs to our signed GitHub Release.
"""

import argparse
import json
from pathlib import Path
import re
import urllib.request


UPSTREAM_MANIFEST_URL = "https://github.com/yuliskov/SmartTubeNext/releases/download/latest/smarttube_beta2.json"


def read_gradle_version(smarttube_dir: Path) -> tuple[str, int]:
    gradle_text = (smarttube_dir / "smarttubetv" / "build.gradle").read_text(encoding="utf-8")
    code_match = re.search(r"versionCode\s+(\d+)", gradle_text)
    name_match = re.search(r'versionName\s+"([^"]+)"', gradle_text)
    if not code_match or not name_match:
        raise RuntimeError("Could not parse versionCode / versionName from smarttubetv/build.gradle")
    return name_match.group(1), int(code_match.group(1))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smarttube-dir", required=True)
    parser.add_argument("--github-repo", default="AWES0ME1/SmartTube-LumaSync")
    parser.add_argument("--release-tag", default=None)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    smarttube_dir = Path(args.smarttube_dir).resolve()
    version_name, version_code = read_gradle_version(smarttube_dir)

    upstream_data = {}
    try:
        req = urllib.request.Request(UPSTREAM_MANIFEST_URL, headers={"User-Agent": "SmartTube-LumaSync-Builder"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            upstream_data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[!] Could not fetch upstream changelog ({exc}); using fallback metadata.")

    rel_tag = args.release_tag or f"v{version_name}"
    base_dl = f"https://github.com/{args.github_repo}/releases/download/{rel_tag}"
    arm64_url = f"{base_dl}/SmartTube_beta_{version_name}_arm64-v8a.apk"
    arm32_url = f"{base_dl}/SmartTube_beta_{version_name}_armeabi-v7a.apk"
    x86_url = f"{base_dl}/SmartTube_beta_{version_name}_x86.apk"

    entry = upstream_data.get(version_name, {})
    changelog = list(entry.get("changelog", ["Updated upstream SmartTube release"]))
    luma_note = "LumaSync 38 Hz Direct OpenGL Hue Bridge (icon-free)"
    if luma_note not in changelog:
        changelog.insert(0, luma_note)

    manifest = {
        "package": {
            "downloadUrlList": [arm32_url],
            "downloadUrlList_arm64-v8a": [arm64_url],
            "downloadUrlList_x86": [x86_url],
        },
        version_name: {
            "versionCode": version_code,
            "changelog": changelog,
        },
    }

    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"[+] Wrote OTA manifest {out_path} (v{version_name}, code={version_code})")


if __name__ == "__main__":
    main()
