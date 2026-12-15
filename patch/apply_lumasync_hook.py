#!/usr/bin/env python3
"""
Idempotent patcher that injects LumaSync's 38 Hz Dual-EGL OpenGL Video Tee + Loopback UDP bridge
and GitHub OTA update URL into a fresh checkout of yuliskov/SmartTube.
"""

import argparse
from pathlib import Path
import re
import shutil
import sys


MARKER = "// LUMASYNC_DIRECT_BRIDGE_PATCHED"


def must_replace(content: str, target: str, replacement: str, label: str) -> str:
    norm_content = content.replace("\r\n", "\n")
    norm_target = target.replace("\r\n", "\n")
    norm_replacement = replacement.replace("\r\n", "\n")
    if norm_target not in norm_content:
        raise RuntimeError(f"Patch target not found for [{label}]")
    return norm_content.replace(norm_target, norm_replacement, 1)


def patch_simple_exoplayer(smarttube_dir: Path, patch_dir: Path) -> None:
    exo_pkg_dir = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "core"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
    )
    if not exo_pkg_dir.is_dir():
        raise RuntimeError(f"ExoPlayer package directory missing: {exo_pkg_dir}")

    # 1. Copy LumaSyncVideoBridge.java next to SimpleExoPlayer.java
    bridge_src = patch_dir / "LumaSyncVideoBridge.java"
    bridge_dst = exo_pkg_dir / "LumaSyncVideoBridge.java"
    shutil.copyfile(bridge_src, bridge_dst)
    print(f"[+] Installed {bridge_dst}")

    # 2. Patch SimpleExoPlayer.java
    exo_file = exo_pkg_dir / "SimpleExoPlayer.java"
    text = exo_file.read_text(encoding="utf-8")
    if MARKER in text:
        print("[=] SimpleExoPlayer.java already patched")
        return

    text = must_replace(
        text,
        "  private boolean isPriorityTaskManagerRegistered;",
        f"  private boolean isPriorityTaskManagerRegistered;\n  {MARKER}\n  private final LumaSyncVideoBridge lumaSyncBridge;",
        "field declaration",
    )

    text = must_replace(
        text,
        "    this.bandwidthMeter = bandwidthMeter;",
        "    this.bandwidthMeter = bandwidthMeter;\n    this.lumaSyncBridge = new LumaSyncVideoBridge(context, drmSessionManager != null);",
        "constructor init",
    )

    text = must_replace(
        text,
        "    audioFocusManager.handleStop();\n    currentCues = Collections.emptyList();\n  }",
        "    audioFocusManager.handleStop();\n    currentCues = Collections.emptyList();\n    lumaSyncBridge.notifyStop();\n  }",
        "stop() hook",
    )

    text = must_replace(
        text,
        "    audioFocusManager.handleStop();\n    player.release();",
        "    audioFocusManager.handleStop();\n    player.release();\n    lumaSyncBridge.release();",
        "release() hook",
    )

    old_set_surface = """  private void setVideoSurfaceInternal(@Nullable Surface surface, boolean ownsSurface) {
    // Note: We don't turn this method into a no-op if the surface is being replaced with itself
    // so as to ensure onRenderedFirstFrame callbacks are still called in this case.
    List<PlayerMessage> messages = new ArrayList<>();
    for (Renderer renderer : renderers) {
      if (renderer.getTrackType() == C.TRACK_TYPE_VIDEO) {
        messages.add(
            player.createMessage(renderer).setType(C.MSG_SET_SURFACE).setPayload(surface).send());
      }
    }
    if (this.surface != null && this.surface != surface) {
      // We're replacing a surface. Block to ensure that it's not accessed after the method returns.
      try {
        for (PlayerMessage message : messages) {
          message.blockUntilDelivered();
        }
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
      }
      // If we created the previous surface, we are responsible for releasing it.
      if (this.ownsSurface) {
        this.surface.release();
      }
    }
    this.surface = surface;
    this.ownsSurface = ownsSurface;
  }"""

    new_set_surface = """  private void setVideoSurfaceInternal(@Nullable Surface surface, boolean ownsSurface) {
    final Surface decoderSurface = lumaSyncBridge.prepareDecoderSurface(surface);
    List<PlayerMessage> messages = new ArrayList<>();
    for (Renderer renderer : renderers) {
      if (renderer.getTrackType() == C.TRACK_TYPE_VIDEO) {
        messages.add(
            player.createMessage(renderer).setType(C.MSG_SET_SURFACE).setPayload(decoderSurface).send());
      }
    }
    if (this.surface != null && this.surface != surface) {
      try {
        for (PlayerMessage message : messages) {
          message.blockUntilDelivered();
        }
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
      }
      lumaSyncBridge.onPreviousSurfaceDetached(surface == null);
      if (this.ownsSurface) {
        this.surface.release();
      }
    } else if (surface == null) {
      lumaSyncBridge.onPreviousSurfaceDetached(true);
    }
    this.surface = surface;
    this.ownsSurface = ownsSurface;
  }"""

    text = must_replace(text, old_set_surface, new_set_surface, "setVideoSurfaceInternal")

    text = must_replace(
        text,
        "    public void onVideoInputFormatChanged(Format format) {\n      videoFormat = format;",
        "    public void onVideoInputFormatChanged(Format format) {\n      videoFormat = format;\n      lumaSyncBridge.onVideoFormatChanged(format);",
        "onVideoInputFormatChanged",
    )

    text = must_replace(
        text,
        "      if (SimpleExoPlayer.this.surface == surface) {",
        "      if (SimpleExoPlayer.this.surface == surface || lumaSyncBridge.isDecoderSurface(surface)) {",
        "onRenderedFirstFrame",
    )

    exo_file.write_text(text, encoding="utf-8")
    print(f"[+] Patched {exo_file}")


def patch_app_branding_and_ota(smarttube_dir: Path, github_repo: str) -> None:
    # Name stbeta flavor "SmartTube Luma" so it coexists cleanly with stock SmartTube
    stbeta_strings = smarttube_dir / "smarttubetv" / "src" / "stbeta" / "res" / "values" / "strings.xml"
    stbeta_strings.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string translatable="false" name="app_name"><![CDATA[SmartTube Luma]]></string>
    <string translatable="false" name="browse_title"><![CDATA[SmartTube Luma]]></string>
</resources>
""",
        encoding="utf-8",
    )
    print(f"[+] Updated branding in {stbeta_strings}")

    manifest_url = f"https://github.com/{github_repo}/releases/download/latest/smarttube_luma.json"
    stbeta_update_xml = smarttube_dir / "common" / "src" / "stbeta" / "res" / "values" / "update_urls.xml"
    stbeta_update_xml.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<resources>
    <string-array name="update_urls">
        <item>{manifest_url}</item>
    </string-array>
</resources>
""",
        encoding="utf-8",
    )
    print(f"[+] Pointed OTA update_urls.xml -> {manifest_url}")


def patch_build_gradle_ndk_optional(smarttube_dir: Path) -> None:
    app_gradle = smarttube_dir / "smarttubetv" / "build.gradle"
    text = app_gradle.read_text(encoding="utf-8").replace("\r\n", "\n")

    # Avoid requiring legacy NDK 21.0.6113669 download just for symbol stripping
    text = re.sub(
        r'^\s*ndkVersion\s+"[^"]+".*$',
        '    // ndkVersion disabled by LumaSync builder (no JNI sources; avoids 1GB NDK download)',
        text,
        flags=re.MULTILINE,
    )
    if 'doNotStrip "**/*.so"' not in text:
        text = text.replace(
            "    packagingOptions {",
            '    packagingOptions {\n        doNotStrip "**/*.so"',
            1,
        )

    app_gradle.write_text(text, encoding="utf-8")
    print(f"[+] Patched {app_gradle} for NDK-free fast builds")

    # Use modern build-tools 34.0.0 instead of legacy 30.0.3 across SharedModules constants
    for rel in [
        Path("SharedModules") / "constants.gradle",
        Path("MediaServiceCore") / "SharedModules" / "constants.gradle",
    ]:
        const_file = smarttube_dir / rel
        if const_file.is_file():
            ctext = const_file.read_text(encoding="utf-8")
            ctext = re.sub(r"buildToolsVersion\s*=\s*'[^']+'", "buildToolsVersion = '34.0.0'", ctext)
            const_file.write_text(ctext, encoding="utf-8")
            print(f"[+] Updated buildToolsVersion -> 34.0.0 in {const_file}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply LumaSync 38 Hz Direct Bridge patch to SmartTube")
    parser.add_argument("--smarttube-dir", required=True, help="Path to SmartTube source root")
    parser.add_argument(
        "--github-repo",
        default="AWES0ME1/SmartTube-LumaSync",
        help="GitHub owner/repo hosting OTA releases",
    )
    args = parser.parse_args()

    smarttube_dir = Path(args.smarttube_dir).resolve()
    patch_dir = Path(__file__).resolve().parent

    patch_simple_exoplayer(smarttube_dir, patch_dir)
    patch_app_branding_and_ota(smarttube_dir, args.github_repo)
    patch_build_gradle_ndk_optional(smarttube_dir)
    print("[SUCCESS] SmartTube LumaSync patch applied cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
