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


def patch_cross_package_backup_migration(smarttube_dir: Path) -> None:
    # 1. Declare MANAGE_EXTERNAL_STORAGE in common AndroidManifest.xml so Android 11-14
    #    allows reading /sdcard/Android/media/org.smarttube.stable and /sdcard/Documents/SmartTubeBackup
    common_manifest = smarttube_dir / "common" / "src" / "main" / "AndroidManifest.xml"
    mtext = common_manifest.read_text(encoding="utf-8")
    if "MANAGE_EXTERNAL_STORAGE" not in mtext:
        mtext = must_replace(
            mtext,
            '    <uses-permission android:name="android.permission.WRITE_EXTERNAL_STORAGE"/>',
            '    <uses-permission android:name="android.permission.WRITE_EXTERNAL_STORAGE"/>\n'
            '    <uses-permission android:name="android.permission.MANAGE_EXTERNAL_STORAGE"/>',
            "common manifest MANAGE_EXTERNAL_STORAGE",
        )
        common_manifest.write_text(mtext, encoding="utf-8")
        print(f"[+] Added MANAGE_EXTERNAL_STORAGE to {common_manifest}")

    if "com.goldenaspens.lumasync" not in mtext:
        mtext = must_replace(
            mtext,
            '        <package android:name="com.google.android.youtube.tv" />',
            '        <package android:name="com.google.android.youtube.tv" />\n'
            '        <package android:name="com.goldenaspens.lumasync" />',
            "common manifest queries LumaSync",
        )
        common_manifest.write_text(mtext, encoding="utf-8")
        print(f"[+] Added com.goldenaspens.lumasync to <queries> in {common_manifest}")

    # 2. Patch BackupAndRestoreManager.java to discover sibling SmartTube backups across Android 11-14 folders
    backup_mgr = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "misc"
        / "BackupAndRestoreManager.java"
    )
    btext = backup_mgr.read_text(encoding="utf-8")
    if "LUMASYNC_CROSS_FLAVOR_BACKUP" not in btext:
        old_init = """        // Fallback dirs: in case multiple app flavors installed
        for (File appDir : appDirs) {
            File backupDir = createBackupDir(appDir);
            if (!mBackupDirs.contains(backupDir)) {
                mBackupDirs.add(backupDir);
            }
        }
    }"""
        new_init = """        // Fallback dirs: in case multiple app flavors installed
        for (File appDir : appDirs) {
            File backupDir = createBackupDir(appDir);
            if (!mBackupDirs.contains(backupDir)) {
                mBackupDirs.add(backupDir);
            }
        }

        // LUMASYNC_CROSS_FLAVOR_BACKUP: Scan sibling SmartTube media & legacy folders directly
        File sdRoot = Environment.getExternalStorageDirectory();
        for (String pkg : Utils.KNOWN_PACKAGES) {
            if (pkg.equals(mContext.getPackageName())) {
                continue;
            }
            if (sdRoot != null) {
                File siblingMediaBackup = createBackupDir(new File(sdRoot, "Android/media/" + pkg + "/data/" + pkg));
                if (!mBackupDirs.contains(siblingMediaBackup)) {
                    mBackupDirs.add(siblingMediaBackup);
                }
                File siblingLegacyBackup = createBackupDir(new File(sdRoot, "data/" + pkg));
                if (!mBackupDirs.contains(siblingLegacyBackup)) {
                    mBackupDirs.add(siblingLegacyBackup);
                }
            }
            File localUnpackedBackup = createBackupDir(new File(externalDir, "data/" + pkg));
            if (!mBackupDirs.contains(localUnpackedBackup)) {
                mBackupDirs.add(localUnpackedBackup);
            }
        }
    }"""
        btext = must_replace(btext, old_init, new_init, "BackupAndRestoreManager.initBackupDirs")

        btext = must_replace(
            btext,
            "        fixFileNames(mSharedPrefsDir);\n",
            '        fixFileNames(mSharedPrefsDir);\n'
            '        FileHelpers.stringToFile(backupName, new File(mFilesDir, ".lumasync_migrated"));\n',
            "BackupAndRestoreManager.restoreData marker",
        )

        btext = must_replace(
            btext,
            "            if (backupDir.exists()) {\n                names.add(parentFile.getName());\n            }",
            "            if (backupDir.exists() && !names.contains(parentFile.getName())) {\n"
            "                names.add(parentFile.getName());\n"
            "            }",
            "BackupAndRestoreManager.getBackupNames dedup",
        )

        old_unpack = """    private void unpackBackupZip() {
        File[] files = FileHelpers.getExternalMediaDirectory(mContext).listFiles();
        if (files != null) {
            for (File file : files) {
                if (file.getName().endsWith(".zip")) {
                    mHelper.unpackTempZip(file);
                    // More than one zip file
                    //break;
                }
            }
        }
    }"""
        new_unpack = """    private void unpackBackupZip() {
        File mediaDir = FileHelpers.getExternalMediaDirectory(mContext);
        if (mediaDir != null) {
            File[] files = mediaDir.listFiles();
            if (files != null) {
                for (File file : files) {
                    if (file.getName().endsWith(".zip")) {
                        mHelper.unpackTempZip(file);
                    }
                }
            }
            File docsBackupDir = new File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOCUMENTS),
                    BackupAndRestoreHelper.BACKUP_FOLDER_NAME
            );
            File[] docZips = docsBackupDir.listFiles();
            if (docZips != null) {
                for (File docZip : docZips) {
                    String zname = docZip.getName();
                    if (!zname.endsWith(".zip") || zname.startsWith(mContext.getPackageName())) {
                        continue;
                    }
                    String ownerPkg = null;
                    for (String pkg : Utils.KNOWN_PACKAGES) {
                        if (zname.startsWith(pkg)) {
                            ownerPkg = pkg;
                            break;
                        }
                    }
                    if (ownerPkg != null && getBackupCheck(ownerPkg) == null) {
                        File tempCopy = new File(mediaDir, "import_" + zname);
                        FileHelpers.copy(docZip, tempCopy);
                        mHelper.unpackTempZip(tempCopy);
                    }
                }
            }
        }
        mBackupDirs.clear();
    }

    public String findUnmigratedSiblingBackup() {
        if (new File(mFilesDir, ".lumasync_migrated").exists()) {
            return null;
        }
        if (hasAccessOnlyToAppFolders()) {
            unpackBackupZip();
        }
        for (String name : getBackupNames()) {
            if (!name.equals(mContext.getPackageName())) {
                File dir = getBackupCheck(name);
                if (dir != null && !FileHelpers.isEmpty(new File(dir, SHARED_PREFS_SUBDIR))) {
                    return name;
                }
            }
        }
        return null;
    }

    public void markMigrationPromptDismissed() {
        FileHelpers.stringToFile("dismissed", new File(mFilesDir, ".lumasync_migrated"));
    }"""
        btext = must_replace(btext, old_unpack, new_unpack, "BackupAndRestoreManager.unpackBackupZip")
        backup_mgr.write_text(btext, encoding="utf-8")
        print(f"[+] Patched cross-flavor backup discovery in {backup_mgr}")

    # 3. Patch BrowsePresenter.java to prompt 1-click login & settings import when an unmigrated backup is detected
    browse_pres = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "app"
        / "presenters"
        / "BrowsePresenter.java"
    )
    ptext = browse_pres.read_text(encoding="utf-8")
    if "LUMASYNC_MIGRATION_PATCHED" not in ptext:
        old_resumed = """    @Override
    public void onViewResumed() {
        super.onViewResumed();

        refreshIfNeeded();
    }"""
        new_resumed = """    // LUMASYNC_MIGRATION_PATCHED
    private static volatile boolean sLumaMigrationCheckedOnce;

    @Override
    public void onViewResumed() {
        super.onViewResumed();

        refreshIfNeeded();
        checkLumaSiblingMigration();
    }

    private void checkLumaSiblingMigration() {
        if (sLumaMigrationCheckedOnce || getView() == null || getContext() == null) {
            return;
        }
        sLumaMigrationCheckedOnce = true;
        final android.content.Context appCtx = getContext().getApplicationContext();
        new Thread(() -> {
            try {
                List<Account> accounts = getSignInService() != null ? getSignInService().getAccounts() : null;
                if (accounts != null && !accounts.isEmpty()) {
                    return;
                }
                final com.liskovsoft.smartyoutubetv2.common.misc.BackupAndRestoreManager backupManager =
                        new com.liskovsoft.smartyoutubetv2.common.misc.BackupAndRestoreManager(appCtx);
                final String sibling = backupManager.findUnmigratedSiblingBackup();
                if (sibling != null) {
                    Utils.postDelayed(() -> {
                        if (getView() == null || getContext() == null) {
                            return;
                        }
                        com.liskovsoft.smartyoutubetv2.common.misc.BackupAndRestoreManager uiMgr =
                                new com.liskovsoft.smartyoutubetv2.common.misc.BackupAndRestoreManager(getContext());
                        com.liskovsoft.smartyoutubetv2.common.utils.AppDialogUtil.showConfirmationDialog(
                                getContext(),
                                "Import login & settings from " + sibling + "?",
                                () -> uiMgr.checkPermAndRestore(sibling),
                                uiMgr::markMigrationPromptDismissed
                        );
                    }, 900);
                }
            } catch (Throwable ignored) {
            }
        }, "LumaMigrationCheck").start();
    }"""
        ptext = must_replace(ptext, old_resumed, new_resumed, "BrowsePresenter.onViewResumed migration hook")
        browse_pres.write_text(ptext, encoding="utf-8")
        print(f"[+] Patched 1-click sibling migration prompt in {browse_pres}")


def patch_performance_and_4k_buffering(smarttube_dir: Path) -> None:
    # 1. Fix 4K/4K60 SABR buffer sizing in ExoPlayerInitializer.java (heap-aware for 32-bit Android TV
    #    + prioritizeTimeOverSizeThresholds + lightweight buffer cap for BrowseActivity card previews)
    exo_init = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "exoplayer"
        / "other"
        / "ExoPlayerInitializer.java"
    )
    etext = exo_init.read_text(encoding="utf-8")
    if "LUMASYNC_4K_BUFFER_FIX" not in etext:
        etext = must_replace(
            etext,
            "    private final int mMaxBufferBytes;\n",
            "    private final int mMaxBufferBytes;\n    private final boolean mIsPreviewPlayer;\n",
            "ExoPlayerInitializer preview field",
        )
        etext = must_replace(
            etext,
            "        mMaxBufferBytes = deviceRam <= 0 ? 196_000_000 : (int)(deviceRam / 18);\n",
            "        mMaxBufferBytes = deviceRam <= 0 ? 196_000_000 : (int)(deviceRam / 18);\n"
            "        mIsPreviewPlayer = (context instanceof android.app.Activity)\n"
            "                && !context.getClass().getName().endsWith(\"PlaybackActivity\");\n",
            "ExoPlayerInitializer preview init",
        )

        old_buf_3304 = """        // Default values
        int minBufferMs = 30_000;
        int maxBufferMs = 30_000;
        int bufferForPlaybackMs = 2_500;
        int bufferForPlaybackAfterRebufferMs = 5_000;

        // The samples from the keyframe before the position are kept: a resume goes back to it inside the buffer, rather than loading
        // its segment again (see ExoPlayerController#setResumePositionMs). Up to a keyframe interval of video played.
        baseBuilder.setBackBuffer(0, true);

        switch (mPlayerData.getVideoBufferType()) {
            case PlayerData.BUFFER_HIGHEST:
                minBufferMs = 50_000;
                maxBufferMs = 100_000;
                // Infinite buffer works awfully on live streams. Constant stuttering.
                //maxBufferMs = 36_000_000; // technical infinity, recommended here a very high number, the max will be based on setTargetBufferBytes() value
                baseBuilder
                        .setTargetBufferBytes(mMaxBufferBytes);
                baseBuilder.setBackBuffer(minBufferMs, true);
                break;
            case PlayerData.BUFFER_HIGH:
                minBufferMs = 50_000;
                maxBufferMs = 50_000;
                baseBuilder.setBackBuffer(minBufferMs, true);
                break;
            case PlayerData.BUFFER_MEDIUM:
                //minBufferMs = 30_000;
                //maxBufferMs = 30_000;
                break;
            case PlayerData.BUFFER_LOW:
                minBufferMs = 5_000; // LIVE fix
                maxBufferMs = 5_000; // LIVE fix
                //bufferForPlaybackMs = 1_000;
                //bufferForPlaybackAfterRebufferMs = 1_000;
                break;
        }

        baseBuilder
                .setBufferDurationsMs(minBufferMs, maxBufferMs, bufferForPlaybackMs, bufferForPlaybackAfterRebufferMs);"""

        old_buf_legacy = """        // Default values
        int minBufferMs = 30_000;
        int maxBufferMs = 30_000;
        int bufferForPlaybackMs = 2_500;
        int bufferForPlaybackAfterRebufferMs = 5_000;

        switch (mPlayerData.getVideoBufferType()) {
            case PlayerData.BUFFER_HIGHEST:
                minBufferMs = 50_000;
                maxBufferMs = 100_000;
                // Infinite buffer works awfully on live streams. Constant stuttering.
                //maxBufferMs = 36_000_000; // technical infinity, recommended here a very high number, the max will be based on setTargetBufferBytes() value
                baseBuilder
                        .setTargetBufferBytes(mMaxBufferBytes);
                baseBuilder.setBackBuffer(minBufferMs, true);
                break;
            case PlayerData.BUFFER_HIGH:
                minBufferMs = 50_000;
                maxBufferMs = 50_000;
                baseBuilder.setBackBuffer(minBufferMs, true);
                break;
            case PlayerData.BUFFER_MEDIUM:
                //minBufferMs = 30_000;
                //maxBufferMs = 30_000;
                break;
            case PlayerData.BUFFER_LOW:
                minBufferMs = 5_000; // LIVE fix
                maxBufferMs = 5_000; // LIVE fix
                //bufferForPlaybackMs = 1_000;
                //bufferForPlaybackAfterRebufferMs = 1_000;
                break;
        }

        baseBuilder
                .setBufferDurationsMs(minBufferMs, maxBufferMs, bufferForPlaybackMs, bufferForPlaybackAfterRebufferMs);"""

        new_buf = """        // LUMASYNC_4K_BUFFER_FIX: Heap-safe 4K SABR forward buffer with time-threshold priority
        long maxJvmHeap = Runtime.getRuntime().maxMemory();
        int safeHeapCap = maxJvmHeap > 0 ? (int) Math.min((maxJvmHeap * 2L) / 5L, 128L * 1024L * 1024L) : 96 * 1024 * 1024;
        int mediumBytes = Math.min(Math.max(safeHeapCap, 64 * 1024 * 1024), 80 * 1024 * 1024);
        int highBytes = Math.min(Math.max(safeHeapCap, 96 * 1024 * 1024), 112 * 1024 * 1024);
        int highestBytes = Math.min(Math.max(safeHeapCap, 112 * 1024 * 1024), 128 * 1024 * 1024);

        int minBufferMs = 40_000;
        int maxBufferMs = 70_000;
        int bufferForPlaybackMs = 2_500;
        int bufferForPlaybackAfterRebufferMs = 5_000;

        if (mIsPreviewPlayer) {
            minBufferMs = 8_000;
            maxBufferMs = 14_000;
            baseBuilder.setTargetBufferBytes(16 * 1024 * 1024);
        } else {
            // Keep samples from the keyframe before playback position for instant segment-free resume (33.04+)
            baseBuilder.setBackBuffer(0, true);
            switch (mPlayerData.getVideoBufferType()) {
                case PlayerData.BUFFER_HIGHEST:
                    minBufferMs = 55_000;
                    maxBufferMs = 100_000;
                    baseBuilder.setTargetBufferBytes(highestBytes);
                    baseBuilder.setBackBuffer(20_000, true);
                    break;
                case PlayerData.BUFFER_HIGH:
                    minBufferMs = 45_000;
                    maxBufferMs = 80_000;
                    baseBuilder.setTargetBufferBytes(highBytes);
                    baseBuilder.setBackBuffer(15_000, true);
                    break;
                case PlayerData.BUFFER_MEDIUM:
                default:
                    baseBuilder.setTargetBufferBytes(mediumBytes);
                    break;
                case PlayerData.BUFFER_LOW:
                    minBufferMs = 12_000;
                    maxBufferMs = 24_000;
                    baseBuilder.setTargetBufferBytes(32 * 1024 * 1024);
                    break;
            }
            baseBuilder.setPrioritizeTimeOverSizeThresholds(true);
        }

        baseBuilder
                .setBufferDurationsMs(minBufferMs, maxBufferMs, bufferForPlaybackMs, bufferForPlaybackAfterRebufferMs);"""
        old_buf = old_buf_3304 if old_buf_3304.replace("\r\n", "\n") in etext.replace("\r\n", "\n") else old_buf_legacy
        etext = must_replace(etext, old_buf, new_buf, "ExoPlayerInitializer 4K buffer fix")
        exo_init.write_text(etext, encoding="utf-8")
        print(f"[+] Patched 32-bit heap-safe 4K60 SABR LoadControl in {exo_init}")

    etext = exo_init.read_text(encoding="utf-8")
    if "LUMASYNC_CLEAN_AUDIO_GAIN" not in etext:
        old_vol_boost = """    private void setupVolumeBoost(SimpleExoPlayer player) {
        // 5.1 audio cannot be boosted (format isn't supported error)
        // also, other 2.0 tracks in 5.1 group is already too loud. so cancel them too.
        float volume = mPlayerTweaksData.isPlayerAutoVolumeEnabled() ? mPlayerData.getPlayerVolume() * 2.0f : mPlayerData.getPlayerVolume();
        if (volume > 1f && Build.VERSION.SDK_INT >= 19) {
            mVolumeBooster = new VolumeBooster(true, volume, player);
            player.addAudioListener(mVolumeBooster);
        }
        mVolumeBoost = Math.max(volume, 1f);
    }"""
        new_vol_boost = """    // LUMASYNC_CLEAN_AUDIO_GAIN: Eliminate hidden 2x*3x (+15.56 dB) LoudnessEnhancer brickwall compressor
    // overdrive at <=100% volume; only attach VolumeBooster when user explicitly boosts volume >100%.
    private void setupVolumeBoost(SimpleExoPlayer player) {
        float volume = mPlayerData.getPlayerVolume();
        if (volume > 1.01f && Build.VERSION.SDK_INT >= 19) {
            mVolumeBooster = new VolumeBooster(true, volume, player);
            player.addAudioListener(mVolumeBooster);
        }
        mVolumeBoost = Math.max(volume, 1f);
    }"""
        etext = must_replace(etext, old_vol_boost, new_vol_boost, "ExoPlayerInitializer clean audio gain")
        exo_init.write_text(etext, encoding="utf-8")
        print(f"[+] Disabled hidden +15.6dB LoudnessEnhancer overdrive in {exo_init}")

    vol_booster = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "exoplayer"
        / "other"
        / "VolumeBooster.java"
    )
    vbtext = vol_booster.read_text(encoding="utf-8")
    if "LUMASYNC_TRUE_DB_GAIN" not in vbtext:
        vbtext = must_replace(
            vbtext,
            "            double gainMb = 20 * Math.log10(mVolume * 3) * 100;",
            "            // LUMASYNC_TRUE_DB_GAIN\n            double gainMb = 20 * Math.log10(mVolume) * 100;",
            "VolumeBooster true dB gain",
        )
        vol_booster.write_text(vbtext, encoding="utf-8")
        print(f"[+] Patched true dB gain calculation in {vol_booster}")

    yt_fmt_info = (
        smarttube_dir
        / "MediaServiceCore"
        / "youtubeapi"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "youtubeapi"
        / "service"
        / "data"
        / "YouTubeMediaItemFormatInfo.java"
    )
    yfitext = yt_fmt_info.read_text(encoding="utf-8")
    if "LUMASYNC_CLEAN_LOUDNESS_NORM" not in yfitext:
        old_vol_lvl = """        if (mLoudnessDb != 0) {
            // Original tv web: Math.min(1, 10 ** (-loudnessDb / 20))
            // -5db...5db (0.7...1.4) Base formula: normalLevel*10^(-db/20)
            // Low test - R.E.M. and high test - Lindemann
            float normalLevel = (float) Math.pow(10.0f, mLoudnessDb / 20.0f);
            if (normalLevel > 1.95) { // don't normalize?
                // System of a Down - Lonely Day
                //normalLevel = 1.0f;
                normalLevel = 1.5f;
            }
            // Calculate the result as subtract of the video volume and the max volume
            result = 2.0f - normalLevel;
        }

        return result / 2;"""
        new_vol_lvl = """        // LUMASYNC_CLEAN_LOUDNESS_NORM: Use official YouTube TV pure linear ITU-R BS.1770 ReplayGain
        // attenuation (without dividing by 2 and re-boosting +15.6dB through LoudnessEnhancer compressor)
        if (mLoudnessDb > 0f) {
            result = Math.max(0.25f, Math.min(1.0f, (float) Math.pow(10.0, -mLoudnessDb / 20.0)));
        }

        return result;"""
        yfitext = must_replace(yfitext, old_vol_lvl, new_vol_lvl, "YouTubeMediaItemFormatInfo pure linear ReplayGain")
        yt_fmt_info.write_text(yfitext, encoding="utf-8")
        print(f"[+] Patched official YouTube TV linear ReplayGain loudness normalization in {yt_fmt_info}")

    media_track_file = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "exoplayer"
        / "selector"
        / "track"
        / "MediaTrack.java"
    )
    mttext = media_track_file.read_text(encoding="utf-8")
    if "LUMASYNC_AUDIO_CODEC_WEIGHTS" not in mttext:
        old_weight = """    public static int getCodecWeight(String codec) {
        return isVP9Codec(codec) ? sVP9Weight : isAVCCodec(codec) ? sAVCWeight : isAV1Codec(codec) ? sAV1Weight : 0;
    }"""
        new_weight = """    // LUMASYNC_AUDIO_CODEC_WEIGHTS: Rank 5.1 (ec-3/ac-3) > native 48kHz Opus > AAC-LC (mp4a.40.2) > HE-AACv2 (mp4a.40.5/29)
    public static int getCodecWeight(String codec) {
        if (codec == null) {
            return 0;
        }
        if (isVP9Codec(codec)) {
            return sVP9Weight;
        }
        if (isAVCCodec(codec)) {
            return sAVCWeight;
        }
        if (isAV1Codec(codec)) {
            return sAV1Weight;
        }
        String c = codec.toLowerCase();
        if (c.contains("ec-3")) {
            return 40;
        }
        if (c.contains("ac-3")) {
            return 36;
        }
        if (c.contains("opus")) {
            return 24;
        }
        if (c.startsWith("mp4a.40.2") || c.equals("mp4a")) {
            return 18;
        }
        if (c.contains("vorbis")) {
            return 12;
        }
        if (c.contains("mp4a")) {
            return 6;
        }
        return 0;
    }"""
        mttext = must_replace(mttext, old_weight, new_weight, "MediaTrack audio codec weights")
        media_track_file.write_text(mttext, encoding="utf-8")
        print(f"[+] Added 48kHz Opus / AAC-LC audio codec quality weights in {media_track_file}")

    audio_track_file = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "exoplayer"
        / "selector"
        / "track"
        / "AudioTrack.java"
    )
    attext = audio_track_file.read_text(encoding="utf-8")
    if "LUMASYNC_HQ_AUDIO_COMPARE" not in attext:
        has_vb = "vbEquals(format, track2.format)" in attext
        if has_vb:
            old_at_cmp = """    @Override
    public int compare(MediaTrack track2) {
        if (format == null) {
            return -1;
        }

        if (track2 == null || track2.format == null) {
            return 1;
        }

        int result = -1;

        if (format.id == null && format.language == null && format.bitrate == -1 && codecEquals(this, track2)) {
            result = 0;
        } else if (Helpers.equals(format.id, track2.format.id) && drcEquals(format, track2.format) && vbEquals(format, track2.format)) {
            result = 1;
        } else if (!codecEquals(this, track2) || !drcEquals(format, track2.format) || !vbEquals(format, track2.format) || bitrateLessOrEquals(track2.format.bitrate, format.bitrate)) {
            result = 0;
        }

        return result;
    }"""
            new_at_cmp = """    // LUMASYNC_HQ_AUDIO_COMPARE: Prevent 48-64kbps 44.1kHz HE-AACv2 Parametric Stereo / DRC / VoiceBoost tracks from
    // overwriting clean 160kbps 48kHz native Opus or 128kbps AAC-LC stereo tracks!
    @Override
    public int compare(MediaTrack track2) {
        if (format == null) {
            return -1;
        }

        if (track2 == null || track2.format == null) {
            return 1;
        }

        if (format.id == null && format.language == null && format.bitrate == -1 && codecEquals(this, track2)) {
            return 0;
        }

        if (Helpers.equals(format.id, track2.format.id) && drcEquals(format, track2.format) && vbEquals(format, track2.format)) {
            return 0;
        }

        boolean vb1 = TrackSelectorUtil.isVb(format);
        boolean vb2 = TrackSelectorUtil.isVb(track2.format);
        if (vb1 != vb2) {
            return !vb1 ? 1 : -1;
        }

        boolean drc1 = TrackSelectorUtil.isDrc(format);
        boolean drc2 = TrackSelectorUtil.isDrc(track2.format);
        if (drc1 != drc2) {
            if (!drc1 && (format.bitrate == -1 || format.bitrate >= 80_000)) {
                return 1;
            }
            if (!drc2 && (track2.format.bitrate == -1 || track2.format.bitrate >= 80_000)) {
                return -1;
            }
        }

        int weight1 = getCodecWeight(format.codecs);
        int weight2 = getCodecWeight(track2.format.codecs);
        if (weight1 != weight2) {
            return weight1 > weight2 ? 1 : -1;
        }

        if (bitrateLessOrEquals(format.bitrate, track2.format.bitrate)
                && bitrateLessOrEquals(track2.format.bitrate, format.bitrate)) {
            return 0;
        }

        return format.bitrate > track2.format.bitrate ? 1 : -1;
    }"""
        else:
            old_at_cmp = """    @Override
    public int compare(MediaTrack track2) {
        if (format == null) {
            return -1;
        }

        if (track2 == null || track2.format == null) {
            return 1;
        }

        int result = -1;

        if (format.id == null && format.language == null && format.bitrate == -1 && codecEquals(this, track2)) {
            result = 0;
        } else if (Helpers.equals(format.id, track2.format.id) && drcEquals(format, track2.format)) {
            result = 1;
        } else if (!codecEquals(this, track2) || !drcEquals(format, track2.format) || bitrateLessOrEquals(track2.format.bitrate, format.bitrate)) {
            result = 0;
        }

        return result;
    }"""
            new_at_cmp = """    // LUMASYNC_HQ_AUDIO_COMPARE: Prevent 48-64kbps 44.1kHz HE-AACv2 Parametric Stereo / DRC tracks from
    // overwriting clean 160kbps 48kHz native Opus or 128kbps AAC-LC stereo tracks!
    @Override
    public int compare(MediaTrack track2) {
        if (format == null) {
            return -1;
        }

        if (track2 == null || track2.format == null) {
            return 1;
        }

        if (format.id == null && format.language == null && format.bitrate == -1 && codecEquals(this, track2)) {
            return 0;
        }

        if (Helpers.equals(format.id, track2.format.id) && drcEquals(format, track2.format)) {
            return 0;
        }

        boolean drc1 = TrackSelectorUtil.isDrc(format);
        boolean drc2 = TrackSelectorUtil.isDrc(track2.format);
        if (drc1 != drc2) {
            if (!drc1 && (format.bitrate == -1 || format.bitrate >= 80_000)) {
                return 1;
            }
            if (!drc2 && (track2.format.bitrate == -1 || track2.format.bitrate >= 80_000)) {
                return -1;
            }
        }

        int weight1 = getCodecWeight(format.codecs);
        int weight2 = getCodecWeight(track2.format.codecs);
        if (weight1 != weight2) {
            return weight1 > weight2 ? 1 : -1;
        }

        if (bitrateLessOrEquals(format.bitrate, track2.format.bitrate)
                && bitrateLessOrEquals(track2.format.bitrate, format.bitrate)) {
            return 0;
        }

        return format.bitrate > track2.format.bitrate ? 1 : -1;
    }"""
        attext = must_replace(attext, old_at_cmp, new_at_cmp, "AudioTrack high-bitrate non-DRC Opus comparator")
        audio_track_file.write_text(attext, encoding="utf-8")
        print(f"[+] Fixed AudioTrack quality comparator (160kbps 48kHz Opus > HE-AACv2/DRC) in {audio_track_file}")

    player_data_file = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "prefs"
        / "PlayerData.java"
    )
    pdtext = player_data_file.read_text(encoding="utf-8")
    if "LUMASYNC_CLEAN_48KHZ_OPUS_DEFAULT" not in pdtext:
        old_get_fmt = """        MediaTrack track = FormatItem.toMediaTrack(format);
        if (track != null) {
            track.isSaved = true;
        }

        return FormatItem.checkFormat(format, type);"""
        new_get_fmt = """        // LUMASYNC_CLEAN_48KHZ_OPUS_DEFAULT: Upgrade sticky low-bitrate/DRC/44.1kHz-MP4A saved stereo
        // formats to native 48kHz non-DRC Opus while preserving user's preferred audio language & 5.1 choices.
        MediaTrack track = FormatItem.toMediaTrack(format);
        if (type == FormatItem.TYPE_AUDIO
                && track != null
                && track.format != null
                && !com.liskovsoft.smartyoutubetv2.common.exoplayer.selector.TrackSelectorUtil.is51Audio(track.format)) {
            String c = track.format.codecs != null ? track.format.codecs.toLowerCase() : "";
            if (track.format.isDrc
                    || (track.format.bitrate > 0 && track.format.bitrate < 140_000)
                    || c.startsWith("mp4a")
                    || c.equals("ac-3")) {
                String lang = track.format.language != null ? track.format.language : "null";
                format = ExoFormatItem.fromAudioSpecs("opus," + lang);
                track = FormatItem.toMediaTrack(format);
            }
        }
        if (track != null) {
            track.isSaved = true;
        }

        return FormatItem.checkFormat(format, type);"""
        pdtext = must_replace(pdtext, old_get_fmt, new_get_fmt, "PlayerData.getFormat 48kHz Opus normalization")
        old_def_aud = """    public FormatItem getDefaultAudioFormat() {
        // Android 4 (probably some others) doesn't support opus (ac3 will be reverted to opus)
        // Note, 5.1 mp4a doesn't work in 5.1 mode
        // Use opus (ac3 fallback) on modern devices. vp9 and opus should be supported at the same time?
        return DeviceHelpers.isVP9ResolutionSupported(2160) ? FormatItem.AUDIO_51_AC3 : FormatItem.AUDIO_HQ_MP4A;
    }"""
        new_def_aud = """    public FormatItem getDefaultAudioFormat() {
        return ExoFormatItem.fromAudioSpecs("opus,null");
    }"""
        pdtext = must_replace(pdtext, old_def_aud, new_def_aud, "PlayerData.getDefaultAudioFormat 48kHz Opus")
        player_data_file.write_text(pdtext, encoding="utf-8")
        print(f"[+] Defaulted & normalized stereo audio to native 48kHz non-DRC Opus in {player_data_file}")

    # 2. Switch media transport off Cronet QUIC UDP (which overflows Android's 165KB kernel UDP Recv-Q
    #    at 4K bitrates while pegging background-priority ChromiumNet CPU, collapsing QUIC cwnd below 1x!)
    #    onto kernel-buffered 1MB-socket HTTP/2 + HTTP/1.1 OkHttp with fast 4s ISP-cache failover,
    #    SABR background session refresh, and crawling-edge cut/failover guard!
    exo_factory = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "exoplayer"
        / "ExoMediaSourceFactory.java"
    )
    sabr_renewal_file = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "sabr"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "source"
        / "sabr"
        / "SabrSessionRenewal.java"
    )
    has_sabr_renewal = sabr_renewal_file.is_file()

    ftext = exo_factory.read_text(encoding="utf-8")
    if "LUMASYNC_OKHTTP_TCP_FAST" not in ftext:
        ftext = must_replace(
            ftext,
            "    private static final int SABR_READ_TIMEOUT_MS = 4_000;",
            "    // LUMASYNC_OKHTTP_TCP_FAST: Keep fast 4,000ms read/connect failover so hanging ISP GGC cache nodes\n"
            "    // switch to Google's Tier-1 CDN before ExoPlayer's 5s playback buffer empties.\n"
            "    private static final int SABR_READ_TIMEOUT_MS = 4_000;",
            "ExoMediaSourceFactory SABR_READ_TIMEOUT_MS",
        )
        old_http_factory = """    private HttpDataSource.Factory buildHttpDataSourceFactory(boolean useBandwidthMeter, int readTimeoutMs) {
        PlayerTweaksData tweaksData = PlayerTweaksData.instance(mContext);
        int source = tweaksData.getPlayerDataSource();
        DefaultBandwidthMeter bandwidthMeter = useBandwidthMeter ? BANDWIDTH_METER : null;
        return source == PlayerTweaksData.PLAYER_DATA_SOURCE_OKHTTP ? buildOkHttpDataSourceFactory(bandwidthMeter, readTimeoutMs) :
                        source == PlayerTweaksData.PLAYER_DATA_SOURCE_CRONET && CronetManager.getEngine(mContext) != null ? buildCronetDataSourceFactory(bandwidthMeter, readTimeoutMs) :
                                buildDefaultHttpDataSourceFactory(bandwidthMeter, readTimeoutMs);
    }"""
        new_http_factory = """    private HttpDataSource.Factory buildHttpDataSourceFactory(boolean useBandwidthMeter, int readTimeoutMs) {
        DefaultBandwidthMeter bandwidthMeter = useBandwidthMeter ? BANDWIDTH_METER : null;
        // Route all media data sources (Default/OkHttp/Cronet) through dedicated 1MB-socket-buffered HTTP/2 OkHttp
        // with zero response-body interceptors and 64KB BufferedInputStream to eliminate QUIC UDP overflow & CLOSE-WAIT churn.
        return buildOkHttpDataSourceFactory(bandwidthMeter, readTimeoutMs);
    }"""
        ftext = must_replace(ftext, old_http_factory, new_http_factory, "ExoMediaSourceFactory route all media->fast OkHttp")

        old_okhttp_builder = """    private HttpDataSource.Factory buildOkHttpDataSourceFactory(DefaultBandwidthMeter bandwidthMeter, int readTimeoutMs) {
        OkHttpClient client = OkHttpManager.instance().getClient();
        if (readTimeoutMs != client.readTimeoutMillis()) {
            client = client.newBuilder().readTimeout(readTimeoutMs, TimeUnit.MILLISECONDS).build(); // shares the connection pool
        }
        OkHttpDataSourceFactory dataSourceFactory = new OkHttpDataSourceFactory(client, USER_AGENT,
                bandwidthMeter);
        addCommonHeaders(dataSourceFactory);
        return dataSourceFactory;
    }"""
        new_okhttp_builder = """    private static javax.net.SocketFactory sHighThroughputTcpFactory;
    private static okhttp3.OkHttpClient sFastMediaHttpClient;

    private static synchronized javax.net.SocketFactory getHighThroughputTcpFactory() {
        if (sHighThroughputTcpFactory == null) {
            final javax.net.SocketFactory delegate = javax.net.SocketFactory.getDefault();
            sHighThroughputTcpFactory = new javax.net.SocketFactory() {
                private java.net.Socket tune(java.net.Socket s) {
                    try {
                        s.setReceiveBufferSize(1024 * 1024);
                        s.setTcpNoDelay(true);
                    } catch (Throwable ignored) {
                    }
                    return s;
                }
                @Override
                public java.net.Socket createSocket() throws IOException {
                    return tune(delegate.createSocket());
                }
                @Override
                public java.net.Socket createSocket(String host, int port) throws IOException {
                    return tune(delegate.createSocket(host, port));
                }
                @Override
                public java.net.Socket createSocket(String host, int port, java.net.InetAddress localHost, int localPort) throws IOException {
                    return tune(delegate.createSocket(host, port, localHost, localPort));
                }
                @Override
                public java.net.Socket createSocket(java.net.InetAddress host, int port) throws IOException {
                    return tune(delegate.createSocket(host, port));
                }
                @Override
                public java.net.Socket createSocket(java.net.InetAddress address, int port, java.net.InetAddress localAddress, int localPort) throws IOException {
                    return tune(delegate.createSocket(address, port, localAddress, localPort));
                }
            };
        }
        return sHighThroughputTcpFactory;
    }

    private static synchronized okhttp3.OkHttpClient getFastMediaHttpClient() {
        if (sFastMediaHttpClient == null) {
            OkHttpClient shared = OkHttpManager.instance().getClient();
            OkHttpClient.Builder b = new OkHttpClient.Builder()
                    .connectTimeout(SABR_READ_TIMEOUT_MS, TimeUnit.MILLISECONDS)
                    .readTimeout(SABR_READ_TIMEOUT_MS, TimeUnit.MILLISECONDS)
                    .writeTimeout(8_000, TimeUnit.MILLISECONDS)
                    .connectionPool(new okhttp3.ConnectionPool(16, 5, TimeUnit.MINUTES))
                    .socketFactory(getHighThroughputTcpFactory())
                    .dns(shared.dns());
            if (android.os.Build.VERSION.SDK_INT >= 21) {
                b.protocols(java.util.Arrays.asList(okhttp3.Protocol.HTTP_2, okhttp3.Protocol.HTTP_1_1));
                b.connectionSpecs(java.util.Arrays.asList(
                        okhttp3.ConnectionSpec.MODERN_TLS,
                        okhttp3.ConnectionSpec.CLEARTEXT));
            } else {
                b.protocols(java.util.Collections.singletonList(okhttp3.Protocol.HTTP_1_1));
                b.connectionSpecs(shared.connectionSpecs());
            }
            if (shared.proxy() != null) {
                b.proxy(shared.proxy());
            }
            sFastMediaHttpClient = b.build();
        }
        return sFastMediaHttpClient;
    }

    private HttpDataSource.Factory buildOkHttpDataSourceFactory(DefaultBandwidthMeter bandwidthMeter, int readTimeoutMs) {
        OkHttpClient client = getFastMediaHttpClient();
        if (readTimeoutMs != client.readTimeoutMillis()) {
            client = client.newBuilder()
                    .connectTimeout(Math.min(readTimeoutMs, 10_000), TimeUnit.MILLISECONDS)
                    .readTimeout(readTimeoutMs, TimeUnit.MILLISECONDS)
                    .build();
        }
        OkHttpDataSourceFactory dataSourceFactory = new OkHttpDataSourceFactory(client, USER_AGENT,
                bandwidthMeter);
        addCommonHeaders(dataSourceFactory);
        return dataSourceFactory;
    }"""
        ftext = must_replace(ftext, old_okhttp_builder, new_okhttp_builder, "ExoMediaSourceFactory 1MB HTTP/2 fast OkHttp")

        if has_sabr_renewal:
            if "new SabrSessionRefresher(" not in ftext:
                old_sabr_manifest = """    private SabrManifest getSabrManifest(MediaItemFormatInfo formatInfo) {
        SabrManifestParser parser = new SabrManifestParser();
        return parser.parse(formatInfo);
    }"""
                new_sabr_manifest = """    private SabrManifest getSabrManifest(MediaItemFormatInfo formatInfo) {
        SabrManifestParser parser = new SabrManifestParser();
        SabrManifest manifest = parser.parse(formatInfo);
        final String videoId = formatInfo != null ? formatInfo.getVideoId() : null;
        if (manifest != null && videoId != null && !videoId.isEmpty()) {
            manifest.setSessionRefresher((reloadPlaybackToken, callback) ->
                    Utils.post(() -> {
                        try {
                            com.liskovsoft.mediaserviceinterfaces.ServiceManager sm =
                                    com.liskovsoft.youtubeapi.service.YouTubeServiceManager.instance();
                            sm.reloadPlayerResponse(videoId, reloadPlaybackToken);
                            com.liskovsoft.sharedutils.rx.RxHelper.execute(
                                    sm.getMediaItemService().getFormatInfoObserve(videoId),
                                    refreshed -> {
                                        com.google.android.exoplayer2.source.sabr.manifest.SabrSession session =
                                                refreshed != null && !refreshed.isUnplayable() && refreshed.containsSabrFormats()
                                                        ? SabrManifestParser.parseSession(refreshed) : null;
                                        callback.onSession(session);
                                    },
                                    error -> {
                                        Log.e(TAG, "SABR session refresh failed for %s: %s", videoId, error.getMessage());
                                        callback.onSession(null);
                                    }
                            );
                        } catch (Throwable t) {
                            Log.e(TAG, "SABR session refresh error: %s", t.getMessage());
                            callback.onSession(null);
                        }
                    })
            );
        }
        return manifest;
    }"""
                ftext = must_replace(ftext, old_sabr_manifest, new_sabr_manifest, "ExoMediaSourceFactory SabrSessionRefresher")

            old_sabr_ds = """    private DataSource.Factory getSabrMediaDataSourceFactory() {
        if (mSabrMediaDataSourceFactory == null) {
            mSabrMediaDataSourceFactory = buildDataSourceFactory(USE_BANDWIDTH_METER, SABR_READ_TIMEOUT_MS);
        }

        return mSabrMediaDataSourceFactory;
    }"""
            new_sabr_ds = """    private DataSource.Factory getSabrMediaDataSourceFactory() {
        if (mSabrMediaDataSourceFactory == null) {
            final DataSource.Factory baseFactory = buildDataSourceFactory(USE_BANDWIDTH_METER, SABR_READ_TIMEOUT_MS);
            mSabrMediaDataSourceFactory = () -> new LumaSabrCrawlGuardDataSource(baseFactory.createDataSource());
        }

        return mSabrMediaDataSourceFactory;
    }

    /**
     * Cuts crawling/trickling SABR responses on congested ISP GGC cache nodes (where trickle packets prevent the 4s
     * socket readTimeout from firing) so DefaultSabrChunkSource immediately switches to Google's Tier-1 CDN via
     * maybeUseNextCdn() and renews crawling sessions via SabrSessionRenewal before ExoPlayer's buffer runs dry.
     */
    private static final class LumaSabrCrawlGuardDataSource implements DataSource,
            com.google.android.exoplayer2.source.sabr.SabrNextHost.Receiver,
            com.google.android.exoplayer2.source.sabr.SabrSessionRenewal.Receiver {
        private static final long CRAWL_WINDOW_MS = 2_800L;
        private static final long COLD_START_TRICKLE_MS = 4_200L;
        private static final long SLOW_OPEN_FAILOVER_MS = 2_200L;
        private static final long MIN_PROVEN_BYTES = 64L * 1024L;
        private static final int MAX_CUTS_PER_SESSION = 3;

        private static long sProvenBytes = 0L;
        private static long sProvenMs = 0L;
        private static int sProvenCount = 0;

        private final DataSource mUpstream;
        private volatile com.google.android.exoplayer2.source.sabr.SabrNextHost mNextHost;
        private volatile com.google.android.exoplayer2.source.sabr.SabrSessionRenewal mSessionRenewal;

        private com.google.android.exoplayer2.upstream.DataSpec mDataSpec;
        private boolean mIsWatched;
        private boolean mWasCut;
        private int mRequestSessionId = -1;
        private int mLastCutSessionId = -2;
        private int mCutsInSession = 0;
        private long mOpenedAtMs;
        private long mFirstByteAtMs;
        private long mLastByteAtMs;
        private long mBytesRead;

        LumaSabrCrawlGuardDataSource(DataSource upstream) {
            mUpstream = upstream;
        }

        private static synchronized void recordProvenTransfer(long bytes, long durationMs) {
            if (bytes < MIN_PROVEN_BYTES || durationMs <= 0L) {
                return;
            }
            if (sProvenCount >= 12) {
                sProvenBytes /= 2L;
                sProvenMs = Math.max(1L, sProvenMs / 2L);
                sProvenCount = 6;
            }
            sProvenBytes += bytes;
            sProvenMs += durationMs;
            sProvenCount++;
        }

        private static synchronized long getProvenKbps() {
            return (sProvenCount >= 2 && sProvenMs > 0L) ? (sProvenBytes * 8L) / sProvenMs : -1L;
        }

        @Override
        public void setNextHost(com.google.android.exoplayer2.source.sabr.SabrNextHost nextHost) {
            mNextHost = nextHost;
        }

        @Override
        public void setSessionRenewal(com.google.android.exoplayer2.source.sabr.SabrSessionRenewal renewal) {
            mSessionRenewal = renewal;
        }

        @Override
        public void addTransferListener(com.google.android.exoplayer2.upstream.TransferListener transferListener) {
            mUpstream.addTransferListener(transferListener);
        }

        @Override
        public long open(com.google.android.exoplayer2.upstream.DataSpec dataSpec) throws IOException {
            mDataSpec = null;
            mIsWatched = false;
            mWasCut = false;
            long t0 = android.os.SystemClock.elapsedRealtime();
            long len = mUpstream.open(dataSpec);
            long openElapsed = android.os.SystemClock.elapsedRealtime() - t0;

            mDataSpec = dataSpec;
            mIsWatched = dataSpec.isFlagSet(com.google.android.exoplayer2.upstream.DataSpec.FLAG_MEDIA_AT_LINE_SPEED);
            com.google.android.exoplayer2.source.sabr.SabrSessionRenewal renewal = mSessionRenewal;
            mRequestSessionId = renewal != null ? renewal.getRequestSessionId() : -1;
            if (mRequestSessionId != mLastCutSessionId) {
                mLastCutSessionId = mRequestSessionId;
                mCutsInSession = 0;
            }
            mOpenedAtMs = android.os.SystemClock.elapsedRealtime();
            mFirstByteAtMs = -1L;
            mLastByteAtMs = -1L;
            mBytesRead = 0L;

            if (openElapsed >= SLOW_OPEN_FAILOVER_MS && mNextHost != null && dataSpec.uri != null) {
                try {
                    mNextHost.moveToNextHost(dataSpec.uri.toString());
                } catch (Throwable ignored) {
                }
            }
            return len;
        }

        @Override
        public int read(byte[] buffer, int offset, int readLength) throws IOException {
            int n = mUpstream.read(buffer, offset, readLength);
            if (!mIsWatched || n <= 0) {
                return n;
            }
            long now = android.os.SystemClock.elapsedRealtime();
            if (mFirstByteAtMs < 0L) {
                mFirstByteAtMs = now;
            }
            mLastByteAtMs = now;
            mBytesRead += n;

            long elapsed = now - mFirstByteAtMs;
            if (elapsed < 1_500L) {
                return n;
            }
            long currentKbps = (mBytesRead * 8L) / Math.max(1L, elapsed);

            com.google.android.exoplayer2.source.sabr.SabrSessionRenewal renewal = mSessionRenewal;
            if (renewal != null && mRequestSessionId >= 0 && renewal.getSessionId() != mRequestSessionId && currentKbps < 5_000L) {
                mWasCut = true;
                throw new HttpDataSource.HttpDataSourceException(
                        new java.net.SocketTimeoutException("SABR session swapped while crawling at " + currentKbps + " kbps"),
                        mDataSpec,
                        HttpDataSource.HttpDataSourceException.TYPE_READ);
            }

            if (elapsed < CRAWL_WINDOW_MS || mCutsInSession >= MAX_CUTS_PER_SESSION) {
                return n;
            }

            long provenKbps = getProvenKbps();
            boolean provenCrawl = provenKbps >= 12_000L && currentKbps < 4_500L && (currentKbps * 4L) < provenKbps;
            boolean coldTrickle = provenKbps < 0L && elapsed >= COLD_START_TRICKLE_MS && currentKbps < 2_200L;
            if (provenCrawl || coldTrickle) {
                mWasCut = true;
                mCutsInSession++;
                if (mCutsInSession >= 2 && renewal != null && mRequestSessionId >= 0) {
                    try {
                        renewal.renewSession(mRequestSessionId);
                    } catch (Throwable ignored) {
                    }
                }
                throw new HttpDataSource.HttpDataSourceException(
                        new java.net.SocketTimeoutException("SABR crawl cut at " + currentKbps + " kbps"),
                        mDataSpec,
                        HttpDataSource.HttpDataSourceException.TYPE_READ);
            }
            return n;
        }

        @androidx.annotation.Nullable
        @Override
        public Uri getUri() {
            return mUpstream.getUri();
        }

        @Override
        public java.util.Map<String, List<String>> getResponseHeaders() {
            return mUpstream.getResponseHeaders();
        }

        @Override
        public void close() throws IOException {
            if (mDataSpec != null && mIsWatched && !mWasCut && mBytesRead >= MIN_PROVEN_BYTES && mLastByteAtMs > mOpenedAtMs) {
                recordProvenTransfer(mBytesRead, mLastByteAtMs - mOpenedAtMs);
            }
            mDataSpec = null;
            mIsWatched = false;
            mUpstream.close();
        }
    }"""
            ftext = must_replace(ftext, old_sabr_ds, new_sabr_ds, "ExoMediaSourceFactory LumaSabrCrawlGuardDataSource")

        exo_factory.write_text(ftext, encoding="utf-8")
        print(f"[+] Patched HTTP/2 4s-failover OkHttp + SABR session refresh & crawl-cut guard in {exo_factory}")

    utils_file = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "utils"
        / "Utils.java"
    )
    utext = utils_file.read_text(encoding="utf-8")
    if "LUMASYNC_PREFER_OKHTTP" not in utext:
        utext = must_replace(
            utext,
            '    private static boolean preferOkHttp() {\n        return Helpers.equalsAny(Build.MODEL, "SHIELD Android TV");\n    }',
            "    // LUMASYNC_PREFER_OKHTTP\n    private static boolean preferOkHttp() {\n        return true;\n    }",
            "Utils.preferOkHttp",
        )
        old_fmt_sup = """    public static boolean isFormatSupported(MediaTrack mediaTrack) {
        if (mediaTrack.isVP9Codec() && !DeviceHelpers.isVP9ResolutionSupported(TrackSelectorUtil.getRealHeight(mediaTrack.format))) {
            return false;
        }"""
        new_fmt_sup = """    public static boolean isFormatSupported(MediaTrack mediaTrack) {
        // LUMASYNC_32BIT_HFR_CAP: On 32-bit Android TV userlands (e.g. Cortex-A35 + Mali-G31 MP2) where the
        // SurfaceView buffer is 1920x1080, 2160p60 (3840x2160@60fps) saturates Amlogic's 5-buffer DW NV12 detiler
        // and 35 Mbps single-core SABR demuxing only to downscale to 1080p. Cap >35fps HFR tracks at 1440p60
        // (1.78x supersampled, locked 60.0fps, 3.5x realtime SABR buffer speed) while keeping full 2160p for <=30fps!
        if (!android.os.Process.is64Bit()
                && mediaTrack != null
                && mediaTrack.format != null
                && mediaTrack.format.frameRate > 35f
                && TrackSelectorUtil.getRealHeight(mediaTrack.format) > 1440) {
            return false;
        }
        if (mediaTrack.isVP9Codec() && !DeviceHelpers.isVP9ResolutionSupported(TrackSelectorUtil.getRealHeight(mediaTrack.format))) {
            return false;
        }"""
        utext = must_replace(utext, old_fmt_sup, new_fmt_sup, "Utils.isFormatSupported 32-bit 1440p60 HFR cap")
        utils_file.write_text(utext, encoding="utf-8")
        print(f"[+] Defaulted Android TV network engine to OkHttp + 32-bit 1440p60 HFR cap in {utils_file}")

    track_sel_mgr = (
        smarttube_dir
        / "common"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "common"
        / "exoplayer"
        / "selector"
        / "TrackSelectorManager.java"
    )
    tsmtext = track_sel_mgr.read_text(encoding="utf-8")
    if "LUMASYNC_32BIT_HFR_DETILER_GUARD" not in tsmtext:
        old_tsm_filter = """                if (!PlayerTweaksData.instance(mContext).isAllFormatsUnlocked() && !Utils.isFormatSupported(mediaTrack)) {
                    continue;
                }"""
        new_tsm_filter = """                // LUMASYNC_32BIT_HFR_DETILER_GUARD: Enforce 1440p60 HFR cap on 32-bit userlands even when
                // migrated prefs have Unlock All Formats enabled, keeping full 2160p (4K) for all <=30fps videos!
                if (rendererIndex == RENDERER_INDEX_VIDEO
                        && !android.os.Process.is64Bit()
                        && format != null
                        && format.frameRate > 35f
                        && TrackSelectorUtil.getRealHeight(format) > 1440) {
                    continue;
                }

                if (!PlayerTweaksData.instance(mContext).isAllFormatsUnlocked() && !Utils.isFormatSupported(mediaTrack)) {
                    continue;
                }"""
        tsmtext = must_replace(tsmtext, old_tsm_filter, new_tsm_filter, "TrackSelectorManager 32-bit 1440p60 HFR guard")
        track_sel_mgr.write_text(tsmtext, encoding="utf-8")
        print(f"[+] Enforced 32-bit 1440p60 HFR detiler/demux guard in {track_sel_mgr}")

    # 3. Fix YouTube SABR 1.0x bitrate server-side pacing in SabrManifest.java + zero-alloc UMPDecoder/SabrStream
    sabr_manifest = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "sabr"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "source"
        / "sabr"
        / "manifest"
        / "SabrManifest.java"
    )
    smtext = sabr_manifest.read_text(encoding="utf-8")
    if "LUMASYNC_SABR_BW_HEADROOM" not in smtext:
        old_bw = """        int bandwidthEstimate = trackType == C.TRACK_TYPE_VIDEO && selectedVideoFormat != null
                ? selectedVideoFormat.bitrate : selectedAudioFormat != null ? selectedAudioFormat.bitrate : -1;"""
        new_bw = """        // LUMASYNC_SABR_BW_HEADROOM: Report broadband link headroom (160 Mbps+) instead of exact 1.0x
        // average track bitrate so YouTube's ustreamer bursts full VBR 4K chunks at line speed!
        int rawTrackBitrate = trackType == C.TRACK_TYPE_VIDEO && selectedVideoFormat != null
                ? selectedVideoFormat.bitrate : selectedAudioFormat != null ? selectedAudioFormat.bitrate : -1;
        long bandwidthEstimate = rawTrackBitrate > 0
                ? Math.max((long) rawTrackBitrate * 8L, 160_000_000L)
                : 160_000_000L;"""
        smtext = must_replace(smtext, old_bw, new_bw, "SabrManifest bandwidthEstimate headroom")
        sabr_manifest.write_text(smtext, encoding="utf-8")
        print(f"[+] Patched SABR ClientAbrState bandwidth headroom (160 Mbps+) in {sabr_manifest}")

    ump_decoder = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "sabr"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "source"
        / "sabr"
        / "parser"
        / "ump"
        / "UMPDecoder.java"
    )
    udtext = ump_decoder.read_text(encoding="utf-8")
    if "LUMASYNC_FAST_VARINT" not in udtext:
        old_varint = """    private long readVarInt(StreamWrapper input) throws IOException, InterruptedException {
        // https://web.archive.org/web/20250430054327/https://github.com/gsuberland/UMP_Format/blob/main/UMP_Format.md
        // https://web.archive.org/web/20250429151021/https://github.com/davidzeng0/innertube/blob/main/googlevideo/ump.md
        byte[] buffer = new byte[1];
        boolean success = input.readFully(buffer, 0, 1, true);
        if (!success) {
            // Expected EOF
            return -1;
        }

        long byteInt = buffer[0] & 0xFF; // convert to unsigned (0..255)
        int size = varIntSize(byteInt);
        long result = 0;
        int shift = 0;

        if (size != 5) {
            shift = 8 - size;
            int mask = (1 << shift) - 1;
            result |= byteInt & mask;
        }

        for (int i : Helpers.range(1, size - 1, 1)) {
            success = input.readFully(buffer, 0, 1, true);
            if (!success) {
                return -1;
            }
            byteInt = buffer[0] & 0xFF; // convert to unsigned (0..255)
            result |= byteInt << shift;
            shift += 8;
        }

        return result;
    }"""
        new_varint = """    // LUMASYNC_FAST_VARINT: Zero-allocation varint reader (eliminates per-part byte[1] + ArrayList boxing)
    private final byte[] varIntScratch = new byte[5];

    private long readVarInt(StreamWrapper input) throws IOException, InterruptedException {
        if (!input.readFully(varIntScratch, 0, 1, true)) {
            return -1;
        }

        long byteInt = varIntScratch[0] & 0xFFL;
        int size = varIntSize(byteInt);
        long result = 0L;
        int shift = 0;

        if (size != 5) {
            shift = 8 - size;
            int mask = (1 << shift) - 1;
            result |= byteInt & mask;
        }

        int extra = size - 1;
        if (extra > 0) {
            if (!input.readFully(varIntScratch, 1, extra, true)) {
                return -1;
            }
            for (int i = 1; i <= extra; i++) {
                result |= (varIntScratch[i] & 0xFFL) << shift;
                shift += 8;
            }
        }

        return result;
    }"""
        udtext = must_replace(udtext, old_varint, new_varint, "UMPDecoder zero-alloc readVarInt")
        old_ext_varint = """    public long readVarInt(ExtractorInput input) throws IOException, InterruptedException {
        return readVarInt(input::readFully);
    }"""
        new_ext_varint = """    public long readVarInt(ExtractorInput input) throws IOException, InterruptedException {
        if (!input.readFully(varIntScratch, 0, 1, true)) {
            return -1;
        }
        long byteInt = varIntScratch[0] & 0xFFL;
        int size = varIntSize(byteInt);
        long result = 0L;
        int shift = 0;
        if (size != 5) {
            shift = 8 - size;
            int mask = (1 << shift) - 1;
            result |= byteInt & mask;
        }
        int extra = size - 1;
        if (extra > 0) {
            if (!input.readFully(varIntScratch, 1, extra, true)) {
                return -1;
            }
            for (int i = 1; i <= extra; i++) {
                result |= (varIntScratch[i] & 0xFFL) << shift;
                shift += 8;
            }
        }
        return result;
    }"""
        udtext = must_replace(udtext, old_ext_varint, new_ext_varint, "UMPDecoder direct ExtractorInput readVarInt")
        ump_decoder.write_text(udtext, encoding="utf-8")
        print(f"[+] Patched zero-allocation UMPDecoder in {ump_decoder}")

    sabr_stream = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "sabr"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "source"
        / "sabr"
        / "parser"
        / "SabrStream.java"
    )
    sstext = sabr_stream.read_text(encoding="utf-8")
    if "LUMASYNC_QUIET_IGNORED_PARTS" not in sstext:
        old_next_part = """            if (contains(KNOWN_PARTS, part.partId)) {
                Log.d(TAG, "Found known part: id=%s, size=%s, position=%s", part.partId, part.size, part.data.getPosition());
                break;
            } else {
                String msg = String.format("Unknown part encountered: id=%s, size=%s, position=%s", part.partId, part.size, part.data.getPosition());"""
        new_next_part = """            // LUMASYNC_QUIET_IGNORED_PARTS: Fast-skip IGNORED_PARTS (47, 52, 53, etc.) without Log.e + String.format
            if (contains(KNOWN_PARTS, part.partId)) {
                Log.d(TAG, "Found known part: id=%s, size=%s, position=%s", part.partId, part.size, part.data.getPosition());
                break;
            } else if (contains(IGNORED_PARTS, part.partId)) {
                part.skip();
            } else {
                String msg = String.format("Unknown part encountered: id=%s, size=%s, position=%s", part.partId, part.size, part.data.getPosition());"""
        sstext = must_replace(sstext, old_next_part, new_next_part, "SabrStream fast-skip IGNORED_PARTS")
        sabr_stream.write_text(sstext, encoding="utf-8")
        print(f"[+] Patched fast-skip for IGNORED_PARTS in {sabr_stream}")

    # 3b. 64KB buffered zero-lambda SabrExtractorInput + primitive LongSparseArray SabrSampleDeduplicator
    #     + 64KB BufferedInputStream OkHttpDataSource + THREAD_PRIORITY_DISPLAY ContainerMediaChunk
    sabr_input = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "sabr"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "source"
        / "sabr"
        / "parser"
        / "misc"
        / "SabrExtractorInput.java"
    )
    sitext = sabr_input.read_text(encoding="utf-8")
    if "LUMASYNC_BUFFERED_SABR_INPUT" not in sitext:
        sitext = must_replace(
            sitext,
            "    private MediaSegmentDataSabrPart data;\n",
            "    private MediaSegmentDataSabrPart data;\n"
            "    // LUMASYNC_BUFFERED_SABR_INPUT: 64KB L1/L2 buffer eliminates 15,000+ 1-byte EBML reads & lambda allocs per chunk\n"
            "    private static final int DIRECT_READ_THRESHOLD = 16 * 1024;\n"
            "    private final byte[] mediaBuf = new byte[64 * 1024];\n"
            "    private int mediaBufPos;\n"
            "    private int mediaBufLimit;\n"
            "    private int partBytesRemainingToFetch;\n",
            "SabrExtractorInput fields",
        )
        if "isInitResponseTold = false;" in sitext:
            sitext = must_replace(
                sitext,
                "        isInitEnded = false;\n        hasMedia = false;\n        isResponseEnded = false;\n        isInitResponseTold = false;\n    }",
                "        isInitEnded = false;\n        hasMedia = false;\n        isResponseEnded = false;\n        isInitResponseTold = false;\n"
                "        mediaBufPos = 0;\n        mediaBufLimit = 0;\n        partBytesRemainingToFetch = 0;\n    }",
                "SabrExtractorInput.init reset buffer (33.02+)",
            )
            sitext = must_replace(
                sitext,
                "        remaining = C.LENGTH_UNSET;\n        hasMedia = false;\n        isResponseEnded = false;\n        isInitResponseTold = false;\n    }",
                "        remaining = C.LENGTH_UNSET;\n        hasMedia = false;\n        isResponseEnded = false;\n        isInitResponseTold = false;\n"
                "        mediaBufPos = 0;\n        mediaBufLimit = 0;\n        partBytesRemainingToFetch = 0;\n    }",
                "SabrExtractorInput.dispose reset buffer (33.02+)",
            )
        else:
            sitext = must_replace(
                sitext,
                "        isInitEnded = false;\n        hasMedia = false;\n        isResponseEnded = false;\n    }",
                "        isInitEnded = false;\n        hasMedia = false;\n        isResponseEnded = false;\n"
                "        mediaBufPos = 0;\n        mediaBufLimit = 0;\n        partBytesRemainingToFetch = 0;\n    }",
                "SabrExtractorInput.init reset buffer",
            )
            sitext = must_replace(
                sitext,
                "        remaining = C.LENGTH_UNSET;\n        hasMedia = false;\n        isResponseEnded = false;\n    }",
                "        remaining = C.LENGTH_UNSET;\n        hasMedia = false;\n        isResponseEnded = false;\n"
                "        mediaBufPos = 0;\n        mediaBufLimit = 0;\n        partBytesRemainingToFetch = 0;\n    }",
                "SabrExtractorInput.dispose reset buffer",
            )
        if "data = null; // the rest of its segment isn't read" in sitext:
            sitext = must_replace(
                sitext,
                "        data = null; // the rest of its segment isn't read",
                "        data = null; // the rest of its segment isn't read\n"
                "        mediaBufPos = 0;\n        mediaBufLimit = 0;\n        partBytesRemainingToFetch = 0;",
                "SabrExtractorInput.endInitResponseAtSample reset buffer",
            )
        old_sabr_rw = """    @Override
    public int read(byte[] buffer, int offset, int length) throws IOException, InterruptedException {
        return forward(length, newLength -> data.data.read(buffer, offset, newLength));
    }

    @Override
    public void readFully(byte[] buffer, int offset, int length) throws IOException, InterruptedException {
        readFully(buffer, offset, length, false);
    }

    @Override
    public boolean readFully(
            byte[] buffer,
            int offset,
            int length,
            boolean allowEndOfInput) throws IOException, InterruptedException {
        return forwardFully(length,
                (total, newLength) -> data.data.readFully(buffer, offset + total, newLength, ALLOW_END_OF_INPUT)
        );
    }

    @Override
    public int skip(int length) throws IOException, InterruptedException {
        return forward(length, newLength -> data.data.skip(newLength));
    }

    @Override
    public void skipFully(int length) throws IOException, InterruptedException {
        skipFully(length, false);
    }

    @Override
    public boolean skipFully(
            int length,
            boolean allowEndOfInput) throws IOException, InterruptedException {
        return forwardFully(length,
                (total, newLength) -> data.data.skipFully(newLength, ALLOW_END_OF_INPUT));
    }"""
        new_sabr_rw = """    @Override
    public int read(byte[] buffer, int offset, int length) throws IOException, InterruptedException {
        if (remaining == 0) {
            return C.RESULT_END_OF_INPUT;
        }
        if (remaining != C.LENGTH_UNSET) {
            length = Math.min(length, remaining);
        }
        int buffered = mediaBufLimit - mediaBufPos;
        if (buffered > 0) {
            if (length == 0) {
                return 0;
            }
            int copy = Math.min(buffered, length);
            System.arraycopy(mediaBuf, mediaBufPos, buffer, offset, copy);
            mediaBufPos += copy;
            position += copy;
            if (remaining != C.LENGTH_UNSET) {
                remaining -= copy;
            }
            return copy;
        }
        fetchData();
        if (data == null) {
            return C.RESULT_END_OF_INPUT;
        }
        if (length == 0) {
            return 0;
        }
        if (length >= DIRECT_READ_THRESHOLD) {
            int directLen = Math.min(partBytesRemainingToFetch, length);
            int n = data.data.read(buffer, offset, directLen);
            if (n > 0) {
                partBytesRemainingToFetch -= n;
                position += n;
                if (remaining != C.LENGTH_UNSET) {
                    remaining -= n;
                }
            }
            return n;
        }
        int toFill = Math.min(mediaBuf.length, partBytesRemainingToFetch);
        int filled = data.data.read(mediaBuf, 0, toFill);
        if (filled <= 0) {
            return filled;
        }
        partBytesRemainingToFetch -= filled;
        int copy = Math.min(filled, length);
        System.arraycopy(mediaBuf, 0, buffer, offset, copy);
        mediaBufPos = copy;
        mediaBufLimit = filled;
        position += copy;
        if (remaining != C.LENGTH_UNSET) {
            remaining -= copy;
        }
        return copy;
    }

    @Override
    public void readFully(byte[] buffer, int offset, int length) throws IOException, InterruptedException {
        readFully(buffer, offset, length, false);
    }

    @Override
    public boolean readFully(
            byte[] buffer,
            int offset,
            int length,
            boolean allowEndOfInput) throws IOException, InterruptedException {
        if (remaining != C.LENGTH_UNSET && length > remaining) {
            throwChunkBoundaryExceeded();
        }
        int buffered = mediaBufLimit - mediaBufPos;
        if (length > 0 && buffered >= length) {
            if (length == 1) {
                buffer[offset] = mediaBuf[mediaBufPos++];
            } else {
                System.arraycopy(mediaBuf, mediaBufPos, buffer, offset, length);
                mediaBufPos += length;
            }
            position += length;
            if (remaining != C.LENGTH_UNSET) {
                remaining -= length;
            }
            return true;
        }
        if (length == 0) {
            fetchData();
            return data != null;
        }
        int total = 0;
        while (total < length) {
            int avail = mediaBufLimit - mediaBufPos;
            if (avail > 0) {
                int copy = Math.min(avail, length - total);
                System.arraycopy(mediaBuf, mediaBufPos, buffer, offset + total, copy);
                mediaBufPos += copy;
                position += copy;
                total += copy;
                continue;
            }
            fetchData();
            if (data == null) {
                if (total > 0) {
                    throwEOFException();
                }
                return false;
            }
            int need = length - total;
            if (need >= DIRECT_READ_THRESHOLD) {
                int chunkLen = Math.min(partBytesRemainingToFetch, need);
                if (!data.data.readFully(buffer, offset + total, chunkLen, ALLOW_END_OF_INPUT)) {
                    throwEOFException();
                }
                partBytesRemainingToFetch -= chunkLen;
                position += chunkLen;
                total += chunkLen;
            } else {
                int toFill = Math.min(mediaBuf.length, partBytesRemainingToFetch);
                int filled = data.data.read(mediaBuf, 0, toFill);
                if (filled == C.RESULT_END_OF_INPUT || filled <= 0) {
                    throwEOFException();
                }
                partBytesRemainingToFetch -= filled;
                mediaBufPos = 0;
                mediaBufLimit = filled;
            }
        }
        if (remaining != C.LENGTH_UNSET) {
            remaining -= length;
        }
        return true;
    }

    @Override
    public int skip(int length) throws IOException, InterruptedException {
        if (remaining == 0) {
            return C.RESULT_END_OF_INPUT;
        }
        if (remaining != C.LENGTH_UNSET) {
            length = Math.min(length, remaining);
        }
        int buffered = mediaBufLimit - mediaBufPos;
        if (buffered > 0) {
            int skipped = Math.min(buffered, length);
            mediaBufPos += skipped;
            position += skipped;
            if (remaining != C.LENGTH_UNSET) {
                remaining -= skipped;
            }
            return skipped;
        }
        fetchData();
        if (data == null) {
            return C.RESULT_END_OF_INPUT;
        }
        if (length == 0) {
            return 0;
        }
        int toSkip = Math.min(partBytesRemainingToFetch, length);
        int skipped = data.data.skip(toSkip);
        if (skipped > 0) {
            partBytesRemainingToFetch -= skipped;
            position += skipped;
            if (remaining != C.LENGTH_UNSET) {
                remaining -= skipped;
            }
        }
        return skipped;
    }

    @Override
    public void skipFully(int length) throws IOException, InterruptedException {
        skipFully(length, false);
    }

    @Override
    public boolean skipFully(
            int length,
            boolean allowEndOfInput) throws IOException, InterruptedException {
        if (remaining != C.LENGTH_UNSET && length > remaining) {
            throwChunkBoundaryExceeded();
        }
        int buffered = mediaBufLimit - mediaBufPos;
        if (length > 0 && buffered >= length) {
            mediaBufPos += length;
            position += length;
            if (remaining != C.LENGTH_UNSET) {
                remaining -= length;
            }
            return true;
        }
        if (length == 0) {
            fetchData();
            return data != null;
        }
        int total = 0;
        while (total < length) {
            int avail = mediaBufLimit - mediaBufPos;
            if (avail > 0) {
                int skipped = Math.min(avail, length - total);
                mediaBufPos += skipped;
                position += skipped;
                total += skipped;
                continue;
            }
            fetchData();
            if (data == null) {
                if (total > 0) {
                    throwEOFException();
                }
                return false;
            }
            int chunkSkip = Math.min(partBytesRemainingToFetch, length - total);
            if (!data.data.skipFully(chunkSkip, ALLOW_END_OF_INPUT)) {
                throwEOFException();
            }
            partBytesRemainingToFetch -= chunkSkip;
            position += chunkSkip;
            total += chunkSkip;
        }
        if (remaining != C.LENGTH_UNSET) {
            remaining -= length;
        }
        return true;
    }"""
        sitext = must_replace(sitext, old_sabr_rw, new_sabr_rw, "SabrExtractorInput 64KB buffered zero-lambda I/O")
        sitext = must_replace(
            sitext,
            "                lastSequenceNumber = data.sequenceNumber;\n"
            "                startPosition = position;\n"
            "                hasMedia |= !data.isInitSegment;",
            "                lastSequenceNumber = data.sequenceNumber;\n"
            "                startPosition = position;\n"
            "                mediaBufPos = 0;\n"
            "                mediaBufLimit = 0;\n"
            "                partBytesRemainingToFetch = data.contentLength;\n"
            "                hasMedia |= !data.isInitSegment;",
            "SabrExtractorInput.fetchData init partBytesRemainingToFetch",
        )
        sabr_input.write_text(sitext, encoding="utf-8")
        print(f"[+] Patched 64KB buffered zero-lambda SabrExtractorInput in {sabr_input}")

    sabr_dedup = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "library"
        / "sabr"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "source"
        / "sabr"
        / "SabrSampleDeduplicator.java"
    )
    sdtext = sabr_dedup.read_text(encoding="utf-8")
    if "LUMASYNC_PRIMITIVE_DEDUP" not in sdtext:
        sdtext = must_replace(
            sdtext,
            "        private final Map<Long, Chunk> queuedSamples = new HashMap<>();",
            "        // LUMASYNC_PRIMITIVE_DEDUP: Zero Long-autoboxing per video/audio frame\n"
            "        private final android.util.LongSparseArray<Chunk> queuedSamples = new android.util.LongSparseArray<>(1024);",
            "SabrSampleDeduplicator LongSparseArray",
        )
        sabr_dedup.write_text(sdtext, encoding="utf-8")
        print(f"[+] Patched zero-boxing LongSparseArray in {sabr_dedup}")

    okhttp_ds = (
        smarttube_dir
        / "exoplayer-amzn-2.10.6"
        / "extensions"
        / "okhttp"
        / "src"
        / "main"
        / "java"
        / "com"
        / "google"
        / "android"
        / "exoplayer2"
        / "ext"
        / "okhttp"
        / "OkHttpDataSource.java"
    )
    odstext = okhttp_ds.read_text(encoding="utf-8")
    if "LUMASYNC_BUFFERED_OKHTTP_STREAM" not in odstext:
        odstext = must_replace(
            odstext,
            "      responseByteStream = responseBody.byteStream();",
            "      // LUMASYNC_BUFFERED_OKHTTP_STREAM: 64KB buffer eliminates 1-byte Okio read overhead in UMP headers\n"
            "      responseByteStream = new java.io.BufferedInputStream(responseBody.byteStream(), 64 * 1024);",
            "OkHttpDataSource 64KB BufferedInputStream",
        )
        okhttp_ds.write_text(odstext, encoding="utf-8")
        print(f"[+] Patched 64KB BufferedInputStream in {okhttp_ds}")

    container_chunk = (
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
        / "source"
        / "chunk"
        / "ContainerMediaChunk.java"
    )
    cctext = container_chunk.read_text(encoding="utf-8")
    if "LUMASYNC_CHUNK_THREAD_PRIO" not in cctext:
        cctext = must_replace(
            cctext,
            "  public final void load() throws IOException, InterruptedException {\n"
            "    DataSpec loadDataSpec = dataSpec.subrange(nextLoadPosition);",
            "  public final void load() throws IOException, InterruptedException {\n"
            "    // LUMASYNC_CHUNK_THREAD_PRIO: Keep 4K60 SABR demuxer above background processes on 4-core TV SoCs\n"
            "    try {\n"
            "      android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_DISPLAY);\n"
            "    } catch (Throwable ignored) {\n"
            "    }\n"
            "    DataSpec loadDataSpec = dataSpec.subrange(nextLoadPosition);",
            "ContainerMediaChunk THREAD_PRIORITY_DISPLAY",
        )
        container_chunk.write_text(cctext, encoding="utf-8")
        print(f"[+] Elevated chunk demuxer thread priority in {container_chunk}")

    # 3c. Eliminate 60fps video choppiness & dropOutputBuffer storms:
    #     - Force direct MesonHwc2 SurfaceView hardware overlay instead of double-composited TextureView
    #     - Pace MediaCodecVideoRenderer to 1 frame per VSYNC (<15.5ms) into SurfaceTexture mailbox + 4ms tick
    surf_frag = (
        smarttube_dir
        / "smarttubetv"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "tv"
        / "ui"
        / "playback"
        / "mod"
        / "surface"
        / "SurfacePlaybackFragment.java"
    )
    sftext = surf_frag.read_text(encoding="utf-8")
    if "LUMASYNC_DIRECT_HWC_SURFACEVIEW" not in sftext:
        old_surf_wrap = """        mVideoSurfaceWrapper = (PlayerTweaksData.instance(getContext()).isTextureViewEnabled() ||
                PlayerData.instance(getContext()).getRotationAngle() != 0) ?
                new TextureViewWrapper(getContext(), root) : new SurfaceViewWrapper(getContext(), root);"""
        new_surf_wrap = """        // LUMASYNC_DIRECT_HWC_SURFACEVIEW: Always use direct HWC SurfaceView overlay on API 21+
        // unless rotation != 0 (eliminates TextureView double-GPU blit & 22% UI RenderThread CPU!)
        mVideoSurfaceWrapper = ((android.os.Build.VERSION.SDK_INT < 21
                && PlayerTweaksData.instance(getContext()).isTextureViewEnabled())
                || PlayerData.instance(getContext()).getRotationAngle() != 0)
                ? new TextureViewWrapper(getContext(), root) : new SurfaceViewWrapper(getContext(), root);"""
        sftext = must_replace(sftext, old_surf_wrap, new_surf_wrap, "SurfacePlaybackFragment direct HWC SurfaceView")
        surf_frag.write_text(sftext, encoding="utf-8")
        print(f"[+] Enforced direct HWC SurfaceView video layer in {surf_frag}")

    mcvr_file = (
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
        / "video"
        / "MediaCodecVideoRenderer.java"
    )
    mvtext = mcvr_file.read_text(encoding="utf-8")
    if "LUMASYNC_BRIDGE_FRAME_PACING" not in mvtext:
        old_v21_release = """    if (Util.SDK_INT >= 21) {
      // Let the underlying framework time the release.
      if (earlyUs < 50000) {
        notifyFrameMetadataListener(presentationTimeUs, adjustedReleaseTimeNs, format);
        renderOutputBufferV21(codec, bufferIndex, presentationTimeUs, adjustedReleaseTimeNs);
        return true;
      }
    }"""
        new_v21_release = """    if (Util.SDK_INT >= 21) {
      // LUMASYNC_BRIDGE_FRAME_PACING: Release 1 frame per VSYNC (<15.5ms) into SurfaceTexture mailbox
      // instead of bursting 3-4 60fps frames (<50ms) at once and dropping 2/3 of them!
      if (com.google.android.exoplayer2.LumaSyncVideoBridge.isBridgeSurface(surface)) {
        if (!com.google.android.exoplayer2.LumaSyncVideoBridge.shouldHoldFrameForBridge(surface, earlyUs)) {
          com.google.android.exoplayer2.LumaSyncVideoBridge.onFrameReleasedToBridge(surface);
          notifyFrameMetadataListener(presentationTimeUs, adjustedReleaseTimeNs, format);
          renderOutputBufferV21(codec, bufferIndex, presentationTimeUs, adjustedReleaseTimeNs);
          return true;
        }
      } else if (earlyUs < 50000) {
        notifyFrameMetadataListener(presentationTimeUs, adjustedReleaseTimeNs, format);
        renderOutputBufferV21(codec, bufferIndex, presentationTimeUs, adjustedReleaseTimeNs);
        return true;
      }
    }"""
        mvtext = must_replace(mvtext, old_v21_release, new_v21_release, "MediaCodecVideoRenderer 60fps SurfaceTexture mailbox pacing")
        old_should_drop = """  protected boolean shouldDropOutputBuffer(
      long earlyUs, long elapsedRealtimeUs, boolean isLastBuffer) {
    return isBufferLate(earlyUs) && !isLastBuffer;
  }"""
        new_should_drop = """  protected boolean shouldDropOutputBuffer(
      long earlyUs, long elapsedRealtimeUs, boolean isLastBuffer) {
    if (com.google.android.exoplayer2.LumaSyncVideoBridge.isBridgeSurface(surface)) {
      return earlyUs < -75000 && !isLastBuffer;
    }
    return isBufferLate(earlyUs) && !isLastBuffer;
  }"""
        mvtext = must_replace(mvtext, old_should_drop, new_should_drop, "MediaCodecVideoRenderer -75ms scheduler jitter tolerance")
        mcvr_file.write_text(mvtext, encoding="utf-8")
        print(f"[+] Patched 60fps SurfaceTexture mailbox frame pacing & jitter tolerance in {mcvr_file}")

    ts_poller = (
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
        / "audio"
        / "AudioTimestampPoller.java"
    )
    tptext = ts_poller.read_text(encoding="utf-8")
    if "LUMASYNC_RETROGRADE_AUDIO_TS_FIX" not in tptext:
        old_ts_wrap = """        if (lastTimestampRawPositionFrames > rawPositionFrames) {
          // The value must have wrapped around.
          rawTimestampFramePositionWrapCount++;
        }"""
        new_ts_wrap = """        // LUMASYNC_RETROGRADE_AUDIO_TS_FIX: Guard against false +27h (1L<<32) wraparound on 1-2 frame
        // Amlogic/Dolby MS12 AudioTrack.getTimestamp retrograde jitter (b/141913031)
        if (lastTimestampRawPositionFrames > rawPositionFrames) {
          if (lastTimestampRawPositionFrames - rawPositionFrames >= 0x7FFFFFFFL) {
            rawTimestampFramePositionWrapCount++;
          } else {
            rawPositionFrames = lastTimestampRawPositionFrames;
          }
        }"""
        tptext = must_replace(tptext, old_ts_wrap, new_ts_wrap, "AudioTimestampPoller retrograde jitter guard")
        ts_poller.write_text(tptext, encoding="utf-8")
        print(f"[+] Fixed false 32-bit AudioTimestamp wraparound on retrograde HAL jitter in {ts_poller}")

    # 4. Silence unconditional Log.d / Log.i String.format + Protobuf reflection spam in release builds
    my_log = (
        smarttube_dir
        / "SharedModules"
        / "sharedutils"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "sharedutils"
        / "mylogger"
        / "Log.java"
    )
    ltext = my_log.read_text(encoding="utf-8")
    if "LUMASYNC_QUIET_LOG" not in ltext:
        old_log_di = """    public static void d(String tag, Object msg, Object... formatArgs) {
        sLogger.d(tag, formatMsg(msg, formatArgs));
    }

    public static void i(String tag, Object msg, Object... formatArgs) {
        sLogger.i(tag, formatMsg(msg, formatArgs));
    }"""
        new_log_di = """    // LUMASYNC_QUIET_LOG: Skip 400+/sec String.format + Protobuf reflection toString() + logd IPC in SystemLogger
    public static void d(String tag, Object msg, Object... formatArgs) {
        if (sLogger instanceof SystemLogger) {
            return;
        }
        sLogger.d(tag, formatMsg(msg, formatArgs));
    }

    public static void i(String tag, Object msg, Object... formatArgs) {
        if (sLogger instanceof SystemLogger) {
            return;
        }
        sLogger.i(tag, formatMsg(msg, formatArgs));
    }"""
        ltext = must_replace(ltext, old_log_di, new_log_di, "Log.d/i SystemLogger fast-path")
        my_log.write_text(ltext, encoding="utf-8")
        print(f"[+] Silenced SABR/UI debug log & reflection spam in {my_log}")

    # 3. Re-enable Glide RAM LruBitmapPool & disk cache for menu thumbnails/icons (fixes menu navigation lag!)
    view_util = (
        smarttube_dir
        / "smarttubetv"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "tv"
        / "util"
        / "ViewUtil.java"
    )
    vtext = view_util.read_text(encoding="utf-8")
    if "LUMASYNC_GLIDE_RAM_CACHE" not in vtext:
        old_glide = """    public static RequestOptions glideOptions() {
        return new RequestOptions()
                .diskCacheStrategy(DiskCacheStrategy.NONE) // ensure start animation from beginning
                .skipMemoryCache(true); // ensure start animation from beginning
    }"""
        new_glide = """    // LUMASYNC_GLIDE_RAM_CACHE: Keep menu thumbnails, channel avatars & sidebar icons in RAM & disk cache!
    private static final RequestOptions CACHED_GLIDE_OPTIONS = new RequestOptions()
            .diskCacheStrategy(DiskCacheStrategy.AUTOMATIC)
            .skipMemoryCache(false);

    public static RequestOptions glideOptions() {
        return CACHED_GLIDE_OPTIONS;
    }"""
        vtext = must_replace(vtext, old_glide, new_glide, "ViewUtil.glideOptions RAM cache")
        view_util.write_text(vtext, encoding="utf-8")
        print(f"[+] Enabled Glide RAM & disk bitmap cache in {view_util}")

    complex_img = (
        smarttube_dir
        / "smarttubetv"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "tv"
        / "ui"
        / "widgets"
        / "complexcardview"
        / "ComplexImageView.java"
    )
    citext = complex_img.read_text(encoding="utf-8")
    if "LUMASYNC_ANIM_PREVIEW_NOCACHE" not in citext:
        citext = must_replace(
            citext,
            "                    .apply(ViewUtil.glideOptions())",
            "                    // LUMASYNC_ANIM_PREVIEW_NOCACHE\n"
            "                    .diskCacheStrategy(com.bumptech.glide.load.engine.DiskCacheStrategy.DATA)\n"
            "                    .skipMemoryCache(true)",
            "ComplexImageView animated WebP restart",
        )
        complex_img.write_text(citext, encoding="utf-8")
        print(f"[+] Preserved animated WebP frame-0 restart in {complex_img}")

    card_pres = (
        smarttube_dir
        / "smarttubetv"
        / "src"
        / "main"
        / "java"
        / "com"
        / "liskovsoft"
        / "smartyoutubetv2"
        / "tv"
        / "presenter"
        / "VideoCardPresenter.java"
    )
    cptext = card_pres.read_text(encoding="utf-8")
    if "LUMASYNC_FAST_CARD_BITMAP" not in cptext:
        cptext = must_replace(
            cptext,
            "        Glide.with(context)\n                //.asBitmap() // disable animation (webp, gif)",
            "        // LUMASYNC_FAST_CARD_BITMAP\n        Glide.with(context)\n                .asBitmap()",
            "VideoCardPresenter.asBitmap",
        )
        cptext = must_replace(
            cptext,
            "                .error(\n"
            "                    // Updated thumbnail url not found\n"
            "                    Glide.with(context)\n"
            "                        .load(video.cardImageUrl) // always working",
            "                .error(\n"
            "                    // Updated thumbnail url not found\n"
            "                    Glide.with(context)\n"
            "                        .asBitmap()\n"
            "                        .load(video.cardImageUrl) // always working",
            "VideoCardPresenter fallback .asBitmap",
        )
        cptext = must_replace(
            cptext,
            "                .diskCacheStrategy(VERSION.SDK_INT > 21 ? DiskCacheStrategy.ALL : DiskCacheStrategy.NONE)\n"
            "                .listener(mErrorListener)",
            "                .diskCacheStrategy(VERSION.SDK_INT > 21 ? DiskCacheStrategy.RESOURCE : DiskCacheStrategy.NONE)\n"
            "                .listener(mErrorListener2)",
            "VideoCardPresenter DiskCacheStrategy.RESOURCE + mErrorListener2",
        )
        cptext = must_replace(
            cptext,
            "                        .listener(mErrorListener)",
            "                        .listener(mErrorListener2)",
            "VideoCardPresenter fallback mErrorListener2",
        )
        card_pres.write_text(cptext, encoding="utf-8")
        print(f"[+] Optimized static bitmap & resized disk cache in {card_pres}")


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
    patch_cross_package_backup_migration(smarttube_dir)
    patch_performance_and_4k_buffering(smarttube_dir)
    print("[SUCCESS] SmartTube LumaSync patch applied cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
