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

        old_buf = """        // Default values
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
        int safeHeapCap = maxJvmHeap > 0 ? (int) Math.min(maxJvmHeap / 3L, 128L * 1024L * 1024L) : 80 * 1024 * 1024;
        int mediumBytes = Math.min(safeHeapCap, 64 * 1024 * 1024);
        int highBytes = Math.min(Math.max(safeHeapCap, 80 * 1024 * 1024), 96 * 1024 * 1024);
        int highestBytes = Math.min(Math.max(safeHeapCap, 96 * 1024 * 1024), 128 * 1024 * 1024);

        int minBufferMs = 35_000;
        int maxBufferMs = 60_000;
        int bufferForPlaybackMs = 2_000;
        int bufferForPlaybackAfterRebufferMs = 4_000;

        if (mIsPreviewPlayer) {
            minBufferMs = 8_000;
            maxBufferMs = 14_000;
            baseBuilder.setTargetBufferBytes(16 * 1024 * 1024);
        } else {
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
        etext = must_replace(etext, old_buf, new_buf, "ExoPlayerInitializer 4K buffer fix")
        exo_init.write_text(etext, encoding="utf-8")
        print(f"[+] Patched 32-bit heap-safe 4K60 SABR LoadControl in {exo_init}")

    # 2. Switch media transport off Cronet QUIC UDP (which overflows Android's 165KB kernel UDP Recv-Q
    #    at 4K bitrates while pegging background-priority ChromiumNet CPU, collapsing QUIC cwnd below 1x!)
    #    onto kernel-buffered OkHttp TCP with 512KB SO_RCVBUF & 10s SABR read timeout!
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
    ftext = exo_factory.read_text(encoding="utf-8")
    if "LUMASYNC_OKHTTP_TCP_FAST" not in ftext:
        ftext = must_replace(
            ftext,
            "    private static final int SABR_READ_TIMEOUT_MS = 4_000;",
            "    // LUMASYNC_OKHTTP_TCP_FAST\n    private static final int SABR_READ_TIMEOUT_MS = 10_000;",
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
        PlayerTweaksData tweaksData = PlayerTweaksData.instance(mContext);
        int source = tweaksData.getPlayerDataSource();
        DefaultBandwidthMeter bandwidthMeter = useBandwidthMeter ? BANDWIDTH_METER : null;
        // Route Cronet (2) and OkHttp (1) through kernel-buffered TCP OkHttp to prevent 32-bit Android TV
        // ChromiumNet QUIC UDP Recv-Q packet drops while keeping DefaultHttpDataSource (0) selectable.
        return (source == PlayerTweaksData.PLAYER_DATA_SOURCE_OKHTTP || source == PlayerTweaksData.PLAYER_DATA_SOURCE_CRONET)
                ? buildOkHttpDataSourceFactory(bandwidthMeter, readTimeoutMs)
                : buildDefaultHttpDataSourceFactory(bandwidthMeter, readTimeoutMs);
    }"""
        ftext = must_replace(ftext, old_http_factory, new_http_factory, "ExoMediaSourceFactory route Cronet->OkHttp")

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

    private static synchronized javax.net.SocketFactory getHighThroughputTcpFactory() {
        if (sHighThroughputTcpFactory == null) {
            final javax.net.SocketFactory delegate = javax.net.SocketFactory.getDefault();
            sHighThroughputTcpFactory = new javax.net.SocketFactory() {
                private java.net.Socket tune(java.net.Socket s) {
                    try {
                        s.setReceiveBufferSize(512 * 1024);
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

    private HttpDataSource.Factory buildOkHttpDataSourceFactory(DefaultBandwidthMeter bandwidthMeter, int readTimeoutMs) {
        OkHttpClient base = OkHttpManager.instance().getClient();
        OkHttpClient client = base.newBuilder()
                .readTimeout(readTimeoutMs, TimeUnit.MILLISECONDS)
                .socketFactory(getHighThroughputTcpFactory())
                .build();
        OkHttpDataSourceFactory dataSourceFactory = new OkHttpDataSourceFactory(client, USER_AGENT,
                bandwidthMeter);
        addCommonHeaders(dataSourceFactory);
        return dataSourceFactory;
    }"""
        ftext = must_replace(ftext, old_okhttp_builder, new_okhttp_builder, "ExoMediaSourceFactory 512KB TCP OkHttp")
        exo_factory.write_text(ftext, encoding="utf-8")
        print(f"[+] Patched kernel-buffered 512KB TCP OkHttp media transport in {exo_factory}")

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
        utils_file.write_text(utext, encoding="utf-8")
        print(f"[+] Defaulted Android TV network engine to OkHttp in {utils_file}")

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
