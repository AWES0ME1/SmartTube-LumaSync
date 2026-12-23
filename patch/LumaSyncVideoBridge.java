package com.google.android.exoplayer2;

import android.annotation.SuppressLint;
import android.annotation.TargetApi;
import android.app.Activity;
import android.content.ComponentName;
import android.content.Context;
import android.content.ContextWrapper;
import android.content.Intent;
import android.content.ServiceConnection;
import android.graphics.SurfaceTexture;
import android.opengl.EGL14;
import android.opengl.EGLConfig;
import android.opengl.EGLContext;
import android.opengl.EGLDisplay;
import android.opengl.EGLExt;
import android.opengl.EGLSurface;
import android.opengl.GLES11Ext;
import android.opengl.GLES20;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Process;
import android.os.SystemClock;
import android.view.Surface;
import com.google.android.exoplayer2.video.ColorInfo;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Zero-overhead Dual-EGL-Context OpenGL ES 2.0 Video Tee + 38 Hz Loopback UDP Sender
 * injected into SmartTube's SimpleExoPlayer for LumaSync Hue Entertainment streaming.
 *
 * - Renders full-resolution 4K/60fps video straight onto SmartTube's native SurfaceView
 *   with exact hardware presentation timestamps (zero MediaProjection, zero top-right cast icon).
 * - Samples 32x18 RGBA thumbnails asynchronously on a second shared-EGL-context background
 *   thread and transmits 2,320-byte UDP packets to 127.0.0.1:21100.
 */
@SuppressLint("NewApi")
@TargetApi(21)
public final class LumaSyncVideoBridge {

  private static final int SAMPLE_W = 64;
  private static final int SAMPLE_H = 36;
  private static final int PIXEL_BYTES = SAMPLE_W * SAMPLE_H * 4;
  private static final int HEADER_BYTES = 16;
  private static final int PACKET_BYTES = HEADER_BYTES + PIXEL_BYTES;
  private static final int LOOPBACK_PORT = 21100;
  private static final long MIN_SAMPLE_INTERVAL_MS = 24L; // Captures 100% of 24/30fps frames + ~38Hz on 60fps
  private static final long MAX_BRIDGE_EARLY_RELEASE_US = 48_000L; // Keep decoder pool fed while gating 1 frame per updateTexImage()
  private static final long MAX_MAILBOX_HOLD_NS = 18_000_000L; // 18ms safety cap while awaiting GL updateTexImage()

  private static final CopyOnWriteArrayList<LumaSyncVideoBridge> ACTIVE_BRIDGES =
      new CopyOnWriteArrayList<>();
  private static volatile LumaSyncVideoBridge sFastBridge;

  private static final byte CMD_FRAME = 1;
  private static final byte CMD_STOP = 2;

  private static final String LUMASYNC_PKG = "com.goldenaspens.lumasync";
  private static final String LUMASYNC_SVC = "com.goldenaspens.lumasync.capture.DirectBridgeService";
  private static final String LUMASYNC_ACTION = "com.goldenaspens.lumasync.ACTION_DIRECT_BRIDGE";

  private static final String VERTEX_SHADER =
      "#ifdef GL_FRAGMENT_PRECISION_HIGH\n"
          + "precision highp float;\n"
          + "#else\n"
          + "precision mediump float;\n"
          + "#endif\n"
          + "attribute vec4 aPosition;\n"
          + "attribute vec4 aTexCoord;\n"
          + "uniform mat4 uTexMatrix;\n"
          + "varying vec2 vTexCoord;\n"
          + "void main() {\n"
          + "  gl_Position = aPosition;\n"
          + "  vTexCoord = (uTexMatrix * aTexCoord).xy;\n"
          + "}\n";

  private static final String FRAGMENT_SHADER =
      "#extension GL_OES_EGL_image_external : require\n"
          + "precision mediump float;\n"
          + "varying vec2 vTexCoord;\n"
          + "uniform samplerExternalOES sTexture;\n"
          + "void main() {\n"
          + "  gl_FragColor = texture2D(sTexture, vTexCoord);\n"
          + "}\n";

  // 16-tap (4x4 stratified bilinear) anti-aliasing shader for the 32x18 sample FBO pass so stars,
  // sparkles, and fine high-frequency textures are area-averaged instead of pinhole-aliased!
  private static final String SAMPLE_BOX16_FRAGMENT_SHADER =
      "#extension GL_OES_EGL_image_external : require\n"
          + "#ifdef GL_FRAGMENT_PRECISION_HIGH\n"
          + "precision highp float;\n"
          + "#else\n"
          + "precision mediump float;\n"
          + "#endif\n"
          + "varying vec2 vTexCoord;\n"
          + "uniform samplerExternalOES sTexture;\n"
          + "uniform vec2 uSubStepX;\n"
          + "uniform vec2 uSubStepY;\n"
          + "void main() {\n"
          + "  vec2 dx0 = -1.5 * uSubStepX;\n"
          + "  vec2 dx1 = -0.5 * uSubStepX;\n"
          + "  vec2 dx2 =  0.5 * uSubStepX;\n"
          + "  vec2 dx3 =  1.5 * uSubStepX;\n"
          + "  vec2 r0 = vTexCoord - 1.5 * uSubStepY;\n"
          + "  vec2 r1 = vTexCoord - 0.5 * uSubStepY;\n"
          + "  vec2 r2 = vTexCoord + 0.5 * uSubStepY;\n"
          + "  vec2 r3 = vTexCoord + 1.5 * uSubStepY;\n"
          + "  vec4 acc =\n"
          + "      texture2D(sTexture, r0 + dx0) + texture2D(sTexture, r0 + dx1) +\n"
          + "      texture2D(sTexture, r0 + dx2) + texture2D(sTexture, r0 + dx3) +\n"
          + "      texture2D(sTexture, r1 + dx0) + texture2D(sTexture, r1 + dx1) +\n"
          + "      texture2D(sTexture, r1 + dx2) + texture2D(sTexture, r1 + dx3) +\n"
          + "      texture2D(sTexture, r2 + dx0) + texture2D(sTexture, r2 + dx1) +\n"
          + "      texture2D(sTexture, r2 + dx2) + texture2D(sTexture, r2 + dx3) +\n"
          + "      texture2D(sTexture, r3 + dx0) + texture2D(sTexture, r3 + dx1) +\n"
          + "      texture2D(sTexture, r3 + dx2) + texture2D(sTexture, r3 + dx3);\n"
          + "  gl_FragColor = acc * 0.0625;\n"
          + "}\n";

  private final Context appContext;
  private final boolean bypassForDrm;

  private HandlerThread displayThread;
  private Handler displayHandler;
  private HandlerThread readbackThread;
  private Handler readbackHandler;

  private EGLDisplay eglDisplay = EGL14.EGL_NO_DISPLAY;
  private EGLConfig eglConfig;
  private EGLContext displayContext = EGL14.EGL_NO_CONTEXT;
  private EGLSurface windowSurface = EGL14.EGL_NO_SURFACE;
  private EGLSurface displayPbuffer = EGL14.EGL_NO_SURFACE;
  private final int[] surfaceDims = new int[2];
  private int cachedSurfaceW = 0;
  private int cachedSurfaceH = 0;
  private int surfaceQueryCountdown = 0;

  private int program;
  private int sampleProgram;
  private int oesTexId;
  private int aPosLoc = -1;
  private int aTexLoc = -1;
  private int uTexMatrixLoc = -1;
  private int sAPosLoc = -1;
  private int sATexLoc = -1;
  private int sUTexMatrixLoc = -1;
  private int sUSubStepXLoc = -1;
  private int sUSubStepYLoc = -1;

  private final int[] sharedTexIds = new int[2];
  private final int[] displayFboIds = new int[2];
  private int writeSlot = 0;
  private boolean hasCompletedSlot = false;

  private EGLContext readbackContext = EGL14.EGL_NO_CONTEXT;
  private EGLSurface readbackPbuffer = EGL14.EGL_NO_SURFACE;
  private final int[] readbackFboIds = new int[2];
  private volatile boolean readbackReady = false;
  private final AtomicBoolean readbackBusy = new AtomicBoolean(false);

  private final ByteBuffer readBuf =
      ByteBuffer.allocateDirect(PIXEL_BYTES).order(ByteOrder.nativeOrder());
  private final byte[] udpBuf = new byte[PACKET_BYTES];
  private final byte[] stopBuf = new byte[HEADER_BYTES];
  private DatagramSocket udpSocket;
  private InetAddress loopbackAddr;
  private DatagramPacket framePacket;
  private DatagramPacket stopPacket;

  private SurfaceTexture surfaceTexture;
  private volatile Surface decoderInputSurface;
  private volatile boolean glInitialized = false;
  private volatile boolean glFailed = false;
  private volatile boolean released = false;
  private volatile boolean isHdrVideo = false;
  private volatile boolean serviceBindRegistered = false;
  private volatile boolean serviceLiveConnected = false;
  private volatile long lastBindAttemptMs = 0L;
  private volatile boolean wasFullscreenSampling = false;

  private final float[] texMatrix = new float[16];
  private final FloatBuffer quadVertices =
      createFloatBuffer(new float[] {-1f, -1f, 1f, -1f, -1f, 1f, 1f, 1f});
  private final FloatBuffer displayTexCoords =
      createFloatBuffer(new float[] {0f, 0f, 1f, 0f, 0f, 1f, 1f, 1f});
  private final FloatBuffer sampleTexCoords =
      createFloatBuffer(new float[] {0f, 1f, 1f, 1f, 0f, 0f, 1f, 0f});

  private long lastSampleMs = 0L;
  private long lastRenderedTimestampNs = Long.MIN_VALUE;
  private boolean hasRenderedValidTimestamp = false;
  private volatile boolean frameQueuedAwaitGl = false;
  private volatile long frameQueuedNanoTime = 0L;
  private final AtomicBoolean renderScheduled = new AtomicBoolean(false);
  private volatile boolean moreFramesAvailable = false;
  private volatile int pendingReadbackSlot = 0;

  private final Runnable drainFramesRunnable =
      new Runnable() {
        @Override
        public void run() {
          renderScheduled.set(false);
          while (moreFramesAvailable && !released) {
            moreFramesAvailable = false;
            renderNextFrameOnGlThread();
          }
        }
      };

  private final Runnable asyncReadbackRunnable =
      new Runnable() {
        @Override
        public void run() {
          performAsyncReadbackAndSend(pendingReadbackSlot);
        }
      };

  private final ServiceConnection serviceConnection =
      new ServiceConnection() {
        @Override
        public void onServiceConnected(ComponentName name, IBinder service) {
          serviceLiveConnected = true;
        }

        @Override
        public void onServiceDisconnected(ComponentName name) {
          serviceLiveConnected = false;
          unbindLumaSyncServiceSafe();
        }

        @Override
        public void onBindingDied(ComponentName name) {
          serviceLiveConnected = false;
          unbindLumaSyncServiceSafe();
        }
      };

  public LumaSyncVideoBridge(Context context, boolean hasDrmSessionManager) {
    this.appContext = context != null ? context.getApplicationContext() : null;
    this.bypassForDrm = hasDrmSessionManager || isNonFullscreenActivityContext(context);

    udpBuf[0] = 'L';
    udpBuf[1] = 'U';
    udpBuf[2] = 'M';
    udpBuf[3] = 'A';
    udpBuf[4] = CMD_FRAME;
    udpBuf[6] = (byte) ((SAMPLE_W >> 8) & 0xFF);
    udpBuf[7] = (byte) (SAMPLE_W & 0xFF);
    udpBuf[8] = (byte) ((SAMPLE_H >> 8) & 0xFF);
    udpBuf[9] = (byte) (SAMPLE_H & 0xFF);

    stopBuf[0] = 'L';
    stopBuf[1] = 'U';
    stopBuf[2] = 'M';
    stopBuf[3] = 'A';
    stopBuf[4] = CMD_STOP;
  }

  private static boolean isNonFullscreenActivityContext(Context ctx) {
    if (ctx == null) {
      return false;
    }
    Context c = ctx;
    int depth = 0;
    while (c instanceof ContextWrapper && !(c instanceof Activity) && depth++ < 12) {
      c = ((ContextWrapper) c).getBaseContext();
    }
    if (c instanceof Activity) {
      String clsName = c.getClass().getName();
      // Only sync fullscreen PlaybackActivity; never sync EmbedPlayerView thumbnail previews on menus
      return !clsName.endsWith("PlaybackActivity");
    }
    return false;
  }

  public boolean isDecoderSurface(Surface candidate) {
    Surface dec = decoderInputSurface;
    return candidate != null && dec != null && candidate == dec;
  }

  private static LumaSyncVideoBridge findBridgeForSurface(Surface surface) {
    if (surface == null) {
      return null;
    }
    LumaSyncVideoBridge fast = sFastBridge;
    if (fast != null && !fast.released && fast.decoderInputSurface == surface) {
      return fast;
    }
    for (int i = 0, n = ACTIVE_BRIDGES.size(); i < n; i++) {
      LumaSyncVideoBridge b = ACTIVE_BRIDGES.get(i);
      if (b != null && !b.released && b.decoderInputSurface == surface) {
        sFastBridge = b;
        return b;
      }
    }
    return null;
  }

  public static boolean isBridgeSurface(Surface surface) {
    return findBridgeForSurface(surface) != null;
  }

  public static boolean shouldHoldFrameForBridge(Surface surface, long earlyUs) {
    LumaSyncVideoBridge bridge = findBridgeForSurface(surface);
    if (bridge == null) {
      return false;
    }
    if (earlyUs >= MAX_BRIDGE_EARLY_RELEASE_US) {
      return true;
    }
    if (bridge.frameQueuedAwaitGl
        && (System.nanoTime() - bridge.frameQueuedNanoTime) < MAX_MAILBOX_HOLD_NS) {
      return true;
    }
    return false;
  }

  public static void onFrameReleasedToBridge(Surface surface) {
    LumaSyncVideoBridge bridge = findBridgeForSurface(surface);
    if (bridge != null) {
      bridge.frameQueuedNanoTime = System.nanoTime();
      bridge.frameQueuedAwaitGl = true;
    }
  }

  public void onVideoFormatChanged(Format format) {
    if (format == null) {
      return;
    }
    ColorInfo ci = format.colorInfo;
    if (ci == null) {
      isHdrVideo = false;
      return;
    }
    isHdrVideo =
        ci.colorTransfer == C.COLOR_TRANSFER_ST2084
            || ci.colorTransfer == C.COLOR_TRANSFER_HLG
            || ci.colorSpace == C.COLOR_SPACE_BT2020;
  }

  public Surface prepareDecoderSurface(final Surface targetOutputSurface) {
    if (Build.VERSION.SDK_INT < 21 || bypassForDrm || released || glFailed) {
      return targetOutputSurface;
    }
    if (targetOutputSurface == null) {
      return null;
    }
    if (!targetOutputSurface.isValid()) {
      return targetOutputSurface;
    }

    if (!ensureGlPipelineInitialized()) {
      return targetOutputSurface;
    }

    ensureLumaSyncServiceBoundAsync();

    final CountDownLatch latch = new CountDownLatch(1);
    displayHandler.post(
        new Runnable() {
          @Override
          public void run() {
            try {
              attachWindowSurfaceOnGlThread(targetOutputSurface);
            } finally {
              latch.countDown();
            }
          }
        });
    try {
      latch.await(1500, TimeUnit.MILLISECONDS);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    }

    Surface dec = decoderInputSurface;
    return dec != null ? dec : targetOutputSurface;
  }

  public void onPreviousSurfaceDetached(final boolean clearedToNull) {
    if (!glInitialized || released || displayHandler == null) {
      return;
    }
    if (!clearedToNull) {
      return;
    }
    final CountDownLatch latch = new CountDownLatch(1);
    displayHandler.post(
        new Runnable() {
          @Override
          public void run() {
            try {
              destroyWindowSurfaceOnGlThread();
              if (eglDisplay != EGL14.EGL_NO_DISPLAY && displayPbuffer != EGL14.EGL_NO_SURFACE) {
                EGL14.eglMakeCurrent(eglDisplay, displayPbuffer, displayPbuffer, displayContext);
              }
            } finally {
              latch.countDown();
            }
          }
        });
    try {
      latch.await(800, TimeUnit.MILLISECONDS);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    }
    notifyStop();
    unbindLumaSyncServiceSafe();
  }

  public void notifyStop() {
    if (readbackHandler != null && !released) {
      readbackHandler.post(
          new Runnable() {
            @Override
            public void run() {
              sendStopPacketOnReadbackThread();
            }
          });
    }
  }

  public void release() {
    if (released) {
      return;
    }
    released = true;
    frameQueuedAwaitGl = false;
    ACTIVE_BRIDGES.remove(this);
    if (sFastBridge == this) {
      sFastBridge = null;
    }

    unbindLumaSyncServiceSafe();

    if (readbackHandler != null) {
      final CountDownLatch rbLatch = new CountDownLatch(1);
      readbackHandler.post(
          new Runnable() {
            @Override
            public void run() {
              try {
                sendStopPacketOnReadbackThread();
                if (udpSocket != null) {
                  try {
                    udpSocket.close();
                  } catch (Throwable ignored) {
                  }
                  udpSocket = null;
                }
                if (readbackFboIds[0] != 0) {
                  try {
                    GLES20.glDeleteFramebuffers(2, readbackFboIds, 0);
                  } catch (Throwable ignored) {
                  }
                  readbackFboIds[0] = 0;
                  readbackFboIds[1] = 0;
                }
                if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
                  try {
                    EGL14.eglMakeCurrent(
                        eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT);
                  } catch (Throwable ignored) {
                  }
                  if (readbackPbuffer != EGL14.EGL_NO_SURFACE) {
                    try {
                      EGL14.eglDestroySurface(eglDisplay, readbackPbuffer);
                    } catch (Throwable ignored) {
                    }
                    readbackPbuffer = EGL14.EGL_NO_SURFACE;
                  }
                  if (readbackContext != EGL14.EGL_NO_CONTEXT) {
                    try {
                      EGL14.eglDestroyContext(eglDisplay, readbackContext);
                    } catch (Throwable ignored) {
                    }
                    readbackContext = EGL14.EGL_NO_CONTEXT;
                  }
                }
              } finally {
                rbLatch.countDown();
              }
            }
          });
      try {
        rbLatch.await(800, TimeUnit.MILLISECONDS);
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
      }
    }
    if (readbackThread != null) {
      try {
        readbackThread.quitSafely();
      } catch (Throwable ignored) {
      }
    }

    if (displayHandler != null) {
      final CountDownLatch dispLatch = new CountDownLatch(1);
      displayHandler.post(
          new Runnable() {
            @Override
            public void run() {
              try {
                if (decoderInputSurface != null) {
                  try {
                    decoderInputSurface.release();
                  } catch (Throwable ignored) {
                  }
                  decoderInputSurface = null;
                }
                if (surfaceTexture != null) {
                  try {
                    surfaceTexture.release();
                  } catch (Throwable ignored) {
                  }
                  surfaceTexture = null;
                }
                if (displayFboIds[0] != 0) {
                  try {
                    GLES20.glDeleteFramebuffers(2, displayFboIds, 0);
                  } catch (Throwable ignored) {
                  }
                }
                if (sharedTexIds[0] != 0) {
                  try {
                    GLES20.glDeleteTextures(2, sharedTexIds, 0);
                  } catch (Throwable ignored) {
                  }
                }
                if (oesTexId != 0) {
                  try {
                    GLES20.glDeleteTextures(1, new int[] {oesTexId}, 0);
                  } catch (Throwable ignored) {
                  }
                  oesTexId = 0;
                }
                if (sampleProgram != 0) {
                  try {
                    GLES20.glDeleteProgram(sampleProgram);
                  } catch (Throwable ignored) {
                  }
                  sampleProgram = 0;
                }
                if (program != 0) {
                  try {
                    GLES20.glDeleteProgram(program);
                  } catch (Throwable ignored) {
                  }
                  program = 0;
                }
                destroyWindowSurfaceOnGlThread();
                if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
                  try {
                    EGL14.eglMakeCurrent(
                        eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT);
                  } catch (Throwable ignored) {
                  }
                  if (displayPbuffer != EGL14.EGL_NO_SURFACE) {
                    try {
                      EGL14.eglDestroySurface(eglDisplay, displayPbuffer);
                    } catch (Throwable ignored) {
                    }
                    displayPbuffer = EGL14.EGL_NO_SURFACE;
                  }
                  if (displayContext != EGL14.EGL_NO_CONTEXT) {
                    try {
                      EGL14.eglDestroyContext(eglDisplay, displayContext);
                    } catch (Throwable ignored) {
                    }
                    displayContext = EGL14.EGL_NO_CONTEXT;
                  }
                  try {
                    EGL14.eglTerminate(eglDisplay);
                  } catch (Throwable ignored) {
                  }
                  eglDisplay = EGL14.EGL_NO_DISPLAY;
                }
              } finally {
                dispLatch.countDown();
              }
            }
          });
      try {
        dispLatch.await(1200, TimeUnit.MILLISECONDS);
      } catch (InterruptedException e) {
        Thread.currentThread().interrupt();
      }
    }
    if (displayThread != null) {
      try {
        displayThread.quitSafely();
      } catch (Throwable ignored) {
      }
    }
  }

  private synchronized boolean ensureGlPipelineInitialized() {
    if (glInitialized) {
      return decoderInputSurface != null;
    }
    if (glFailed) {
      return false;
    }

    displayThread = new HandlerThread("LumaSTVideoGL", Process.THREAD_PRIORITY_URGENT_DISPLAY);
    displayThread.start();
    displayHandler = new Handler(displayThread.getLooper());

    readbackThread = new HandlerThread("LumaSTReadGL", Process.THREAD_PRIORITY_BACKGROUND);
    readbackThread.start();
    readbackHandler = new Handler(readbackThread.getLooper());

    final CountDownLatch dispLatch = new CountDownLatch(1);
    final boolean[] dispOk = new boolean[] {false};
    displayHandler.post(
        new Runnable() {
          @Override
          public void run() {
            try {
              initDisplayGlOnThread();
              dispOk[0] = true;
            } catch (Throwable t) {
              dispOk[0] = false;
            } finally {
              dispLatch.countDown();
            }
          }
        });
    try {
      dispLatch.await(3000, TimeUnit.MILLISECONDS);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    }

    if (!dispOk[0] || decoderInputSurface == null) {
      glFailed = true;
      return false;
    }

    final CountDownLatch rbLatch = new CountDownLatch(1);
    readbackHandler.post(
        new Runnable() {
          @Override
          public void run() {
            try {
              initUdpOnReadbackThread();
              initReadbackGlOnThread();
              readbackReady = true;
            } catch (Throwable t) {
              readbackReady = false;
            } finally {
              rbLatch.countDown();
            }
          }
        });
    try {
      rbLatch.await(2000, TimeUnit.MILLISECONDS);
    } catch (InterruptedException e) {
      Thread.currentThread().interrupt();
    }

    glInitialized = true;
    ACTIVE_BRIDGES.addIfAbsent(this);
    sFastBridge = this;
    return true;
  }

  private void ensureLumaSyncServiceBoundAsync() {
    if (appContext == null || serviceLiveConnected || readbackHandler == null) {
      return;
    }
    readbackHandler.post(
        new Runnable() {
          @Override
          public void run() {
            ensureLumaSyncServiceBoundOnThread();
          }
        });
  }

  private synchronized void ensureLumaSyncServiceBoundOnThread() {
    if (serviceLiveConnected || released || appContext == null) {
      return;
    }
    long now = SystemClock.uptimeMillis();
    if (now - lastBindAttemptMs < 1200L) {
      return;
    }
    lastBindAttemptMs = now;
    if (serviceBindRegistered) {
      try {
        appContext.unbindService(serviceConnection);
      } catch (Throwable ignored) {
      }
      serviceBindRegistered = false;
    }
    try {
      Intent intent = new Intent(LUMASYNC_ACTION);
      intent.setComponent(new ComponentName(LUMASYNC_PKG, LUMASYNC_SVC));
      serviceBindRegistered =
          appContext.bindService(
              intent,
              serviceConnection,
              Context.BIND_AUTO_CREATE | Context.BIND_IMPORTANT);
    } catch (Throwable ignored) {
      serviceBindRegistered = false;
    }
  }

  private synchronized void unbindLumaSyncServiceSafe() {
    serviceLiveConnected = false;
    if (appContext != null && serviceBindRegistered) {
      serviceBindRegistered = false;
      try {
        appContext.unbindService(serviceConnection);
      } catch (Throwable ignored) {
      }
    }
  }

  private void initUdpOnReadbackThread() {
    try {
      loopbackAddr = InetAddress.getByName("127.0.0.1");
      udpSocket = new DatagramSocket();
      framePacket = new DatagramPacket(udpBuf, PACKET_BYTES, loopbackAddr, LOOPBACK_PORT);
      stopPacket = new DatagramPacket(stopBuf, stopBuf.length, loopbackAddr, LOOPBACK_PORT);
    } catch (Throwable ignored) {
    }
  }

  private void sendStopPacketOnReadbackThread() {
    try {
      if (udpSocket == null) {
        initUdpOnReadbackThread();
      }
      if (udpSocket != null && stopPacket != null) {
        udpSocket.send(stopPacket);
      }
    } catch (Throwable ignored) {
    }
  }

  private void initDisplayGlOnThread() {
    eglDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY);
    if (eglDisplay == EGL14.EGL_NO_DISPLAY) {
      throw new IllegalStateException("eglGetDisplay failed");
    }
    int[] vers = new int[2];
    if (!EGL14.eglInitialize(eglDisplay, vers, 0, vers, 1)) {
      throw new IllegalStateException("eglInitialize failed");
    }

    int[] attribs =
        new int[] {
          EGL14.EGL_RED_SIZE, 8,
          EGL14.EGL_GREEN_SIZE, 8,
          EGL14.EGL_BLUE_SIZE, 8,
          EGL14.EGL_ALPHA_SIZE, 8,
          EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
          EGL14.EGL_SURFACE_TYPE, EGL14.EGL_WINDOW_BIT | EGL14.EGL_PBUFFER_BIT,
          EGL14.EGL_NONE
        };
    EGLConfig[] configs = new EGLConfig[1];
    int[] num = new int[1];
    if (!EGL14.eglChooseConfig(eglDisplay, attribs, 0, configs, 0, 1, num, 0) || num[0] <= 0) {
      throw new IllegalStateException("No EGLConfig");
    }
    eglConfig = configs[0];

    displayContext =
        EGL14.eglCreateContext(
            eglDisplay,
            eglConfig,
            EGL14.EGL_NO_CONTEXT,
            new int[] {EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE},
            0);
    if (displayContext == EGL14.EGL_NO_CONTEXT) {
      throw new IllegalStateException("eglCreateContext failed");
    }

    displayPbuffer =
        EGL14.eglCreatePbufferSurface(
            eglDisplay,
            eglConfig,
            new int[] {EGL14.EGL_WIDTH, 16, EGL14.EGL_HEIGHT, 16, EGL14.EGL_NONE},
            0);
    if (!EGL14.eglMakeCurrent(eglDisplay, displayPbuffer, displayPbuffer, displayContext)) {
      throw new IllegalStateException("eglMakeCurrent failed");
    }

    program = createProgram(VERTEX_SHADER, FRAGMENT_SHADER);
    aPosLoc = GLES20.glGetAttribLocation(program, "aPosition");
    aTexLoc = GLES20.glGetAttribLocation(program, "aTexCoord");
    uTexMatrixLoc = GLES20.glGetUniformLocation(program, "uTexMatrix");

    sampleProgram = createProgram(VERTEX_SHADER, SAMPLE_BOX16_FRAGMENT_SHADER);
    sAPosLoc = GLES20.glGetAttribLocation(sampleProgram, "aPosition");
    sATexLoc = GLES20.glGetAttribLocation(sampleProgram, "aTexCoord");
    sUTexMatrixLoc = GLES20.glGetUniformLocation(sampleProgram, "uTexMatrix");
    sUSubStepXLoc = GLES20.glGetUniformLocation(sampleProgram, "uSubStepX");
    sUSubStepYLoc = GLES20.glGetUniformLocation(sampleProgram, "uSubStepY");

    int[] tex = new int[1];
    GLES20.glGenTextures(1, tex, 0);
    oesTexId = tex[0];
    GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTexId);
    GLES20.glTexParameteri(
        GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR);
    GLES20.glTexParameteri(
        GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR);
    GLES20.glTexParameteri(
        GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
    GLES20.glTexParameteri(
        GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);

    GLES20.glGenTextures(2, sharedTexIds, 0);
    GLES20.glGenFramebuffers(2, displayFboIds, 0);
    for (int i = 0; i < 2; i++) {
      GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, sharedTexIds[i]);
      GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR);
      GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR);
      GLES20.glTexParameteri(
          GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE);
      GLES20.glTexParameteri(
          GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE);
      GLES20.glTexImage2D(
          GLES20.GL_TEXTURE_2D,
          0,
          GLES20.GL_RGBA,
          SAMPLE_W,
          SAMPLE_H,
          0,
          GLES20.GL_RGBA,
          GLES20.GL_UNSIGNED_BYTE,
          null);

      GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, displayFboIds[i]);
      GLES20.glFramebufferTexture2D(
          GLES20.GL_FRAMEBUFFER,
          GLES20.GL_COLOR_ATTACHMENT0,
          GLES20.GL_TEXTURE_2D,
          sharedTexIds[i],
          0);
      if (GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER)
          != GLES20.GL_FRAMEBUFFER_COMPLETE) {
        throw new IllegalStateException("Display FBO incomplete");
      }
    }
    GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
    GLES20.glFlush();

    surfaceTexture = new SurfaceTexture(oesTexId);
    surfaceTexture.setOnFrameAvailableListener(
        new SurfaceTexture.OnFrameAvailableListener() {
          @Override
          public void onFrameAvailable(SurfaceTexture st) {
            moreFramesAvailable = true;
            if (renderScheduled.compareAndSet(false, true)) {
              displayHandler.post(drainFramesRunnable);
            }
          }
        },
        displayHandler);
    decoderInputSurface = new Surface(surfaceTexture);
  }

  private void initReadbackGlOnThread() {
    readbackContext =
        EGL14.eglCreateContext(
            eglDisplay,
            eglConfig,
            displayContext,
            new int[] {EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE},
            0);
    if (readbackContext == EGL14.EGL_NO_CONTEXT) {
      throw new IllegalStateException("readback context failed");
    }
    readbackPbuffer =
        EGL14.eglCreatePbufferSurface(
            eglDisplay,
            eglConfig,
            new int[] {EGL14.EGL_WIDTH, SAMPLE_W, EGL14.EGL_HEIGHT, SAMPLE_H, EGL14.EGL_NONE},
            0);
    if (!EGL14.eglMakeCurrent(eglDisplay, readbackPbuffer, readbackPbuffer, readbackContext)) {
      throw new IllegalStateException("readback makeCurrent failed");
    }

    GLES20.glGenFramebuffers(2, readbackFboIds, 0);
    for (int i = 0; i < 2; i++) {
      GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, readbackFboIds[i]);
      GLES20.glFramebufferTexture2D(
          GLES20.GL_FRAMEBUFFER,
          GLES20.GL_COLOR_ATTACHMENT0,
          GLES20.GL_TEXTURE_2D,
          sharedTexIds[i],
          0);
      if (GLES20.glCheckFramebufferStatus(GLES20.GL_FRAMEBUFFER)
          != GLES20.GL_FRAMEBUFFER_COMPLETE) {
        throw new IllegalStateException("Readback FBO incomplete");
      }
    }
    GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
  }

  private void attachWindowSurfaceOnGlThread(Surface outputSurface) {
    if (released || eglDisplay == EGL14.EGL_NO_DISPLAY || eglConfig == null) {
      return;
    }
    destroyWindowSurfaceOnGlThread();
    if (outputSurface == null || !outputSurface.isValid()) {
      return;
    }
    try {
      windowSurface =
          EGL14.eglCreateWindowSurface(
              eglDisplay, eglConfig, outputSurface, new int[] {EGL14.EGL_NONE}, 0);
      if (windowSurface != EGL14.EGL_NO_SURFACE) {
        EGL14.eglMakeCurrent(eglDisplay, windowSurface, windowSurface, displayContext);
        EGL14.eglSwapInterval(eglDisplay, 1);
        queryAndCacheSurfaceDimensions();
        surfaceQueryCountdown = 120;
        hasCompletedSlot = false;
        hasRenderedValidTimestamp = false;
        frameQueuedAwaitGl = false;
      }
    } catch (Throwable t) {
      windowSurface = EGL14.EGL_NO_SURFACE;
      cachedSurfaceW = 0;
      cachedSurfaceH = 0;
      hasCompletedSlot = false;
    }
  }

  private void destroyWindowSurfaceOnGlThread() {
    if (windowSurface != EGL14.EGL_NO_SURFACE && eglDisplay != EGL14.EGL_NO_DISPLAY) {
      try {
        EGL14.eglMakeCurrent(
            eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT);
        EGL14.eglDestroySurface(eglDisplay, windowSurface);
      } catch (Throwable ignored) {
      }
      windowSurface = EGL14.EGL_NO_SURFACE;
      cachedSurfaceW = 0;
      cachedSurfaceH = 0;
      hasCompletedSlot = false;
    }
  }

  private void queryAndCacheSurfaceDimensions() {
    if (windowSurface == EGL14.EGL_NO_SURFACE || eglDisplay == EGL14.EGL_NO_DISPLAY) {
      return;
    }
    surfaceDims[0] = 0;
    surfaceDims[1] = 0;
    EGL14.eglQuerySurface(eglDisplay, windowSurface, EGL14.EGL_WIDTH, surfaceDims, 0);
    EGL14.eglQuerySurface(eglDisplay, windowSurface, EGL14.EGL_HEIGHT, surfaceDims, 1);
    if (surfaceDims[0] > 0 && surfaceDims[1] > 0) {
      cachedSurfaceW = surfaceDims[0];
      cachedSurfaceH = surfaceDims[1];
    }
  }

  private void renderNextFrameOnGlThread() {
    if (released || surfaceTexture == null) {
      return;
    }
    EGLSurface activeSurface =
        windowSurface != EGL14.EGL_NO_SURFACE ? windowSurface : displayPbuffer;
    if (activeSurface == EGL14.EGL_NO_SURFACE) {
      return;
    }
    if (!activeSurface.equals(EGL14.eglGetCurrentSurface(EGL14.EGL_DRAW))) {
      if (!EGL14.eglMakeCurrent(eglDisplay, activeSurface, activeSurface, displayContext)) {
        return;
      }
    }

    try {
      surfaceTexture.updateTexImage();
    } catch (Throwable t) {
      frameQueuedAwaitGl = false;
      return;
    } finally {
      frameQueuedAwaitGl = false;
    }

    long frameTimestampNs = surfaceTexture.getTimestamp();
    if (hasRenderedValidTimestamp
        && frameTimestampNs != 0L
        && frameTimestampNs == lastRenderedTimestampNs) {
      return;
    }
    if (frameTimestampNs != 0L) {
      lastRenderedTimestampNs = frameTimestampNs;
      hasRenderedValidTimestamp = true;
    }

    surfaceTexture.getTransformMatrix(texMatrix);

    int w = 1920;
    int h = 1080;
    int renderedMaxDim = 0;
    boolean hasWindow = windowSurface != EGL14.EGL_NO_SURFACE;
    if (hasWindow) {
      if (cachedSurfaceW <= 0 || cachedSurfaceH <= 0 || --surfaceQueryCountdown <= 0) {
        queryAndCacheSurfaceDimensions();
        surfaceQueryCountdown = 120;
      }
      w = cachedSurfaceW > 0 ? cachedSurfaceW : 1920;
      h = cachedSurfaceH > 0 ? cachedSurfaceH : 1080;
      renderedMaxDim = Math.max(w, h);
    }

    boolean isFullscreenNow = hasWindow && renderedMaxDim >= 960;
    if (!isFullscreenNow && wasFullscreenSampling) {
      wasFullscreenSampling = false;
      notifyStop();
    } else if (isFullscreenNow) {
      wasFullscreenSampling = true;
    }

    // Render tiny 32x18 Hue FBO BEFORE windowSurface swap so eglSwapBuffers flushes both jobs
    // in a single Mali-G31 command batch without a second glFlush() kernel ioctl!
    long now = SystemClock.uptimeMillis();
    boolean didSampleThisFrame = false;
    int completedReadSlot = 0;
    boolean canReadPrevious = false;
    if (isFullscreenNow
        && now - lastSampleMs >= MIN_SAMPLE_INTERVAL_MS
        && !readbackBusy.get()) {
      lastSampleMs = now;
      didSampleThisFrame = true;
      final int currentWriteSlot = writeSlot;
      completedReadSlot = 1 - currentWriteSlot;
      canReadPrevious = hasCompletedSlot;
      writeSlot = completedReadSlot;
      hasCompletedSlot = true;

      GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, displayFboIds[currentWriteSlot]);
      GLES20.glViewport(0, 0, SAMPLE_W, SAMPLE_H);
      drawAntiAliasedSampleQuad(sampleTexCoords);
    }

    // Full-resolution video display blit onto SurfaceView HWC layer in FIFO queue mode (swapInterval 1)
    if (hasWindow) {
      GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
      GLES20.glViewport(0, 0, w, h);
      drawOesQuad(displayTexCoords);
      if (frameTimestampNs > 0L) {
        try {
          EGLExt.eglPresentationTimeANDROID(eglDisplay, windowSurface, frameTimestampNs);
        } catch (Throwable ignored) {
        }
      }
      EGL14.eglSwapBuffers(eglDisplay, windowSurface);
    }

    if (didSampleThisFrame) {
      if (readbackReady) {
        if (canReadPrevious && readbackBusy.compareAndSet(false, true)) {
          pendingReadbackSlot = completedReadSlot;
          readbackHandler.post(asyncReadbackRunnable);
        }
      } else if (canReadPrevious) {
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, displayFboIds[completedReadSlot]);
        readBuf.rewind();
        GLES20.glReadPixels(
            0, 0, SAMPLE_W, SAMPLE_H, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, readBuf);
        GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
        transmitSampleBytes();
      }
    }
  }

  private void performAsyncReadbackAndSend(int slot) {
    try {
      if (released || !readbackReady) {
        return;
      }
      GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, readbackFboIds[slot]);
      readBuf.rewind();
      GLES20.glReadPixels(
          0, 0, SAMPLE_W, SAMPLE_H, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, readBuf);
      GLES20.glBindFramebuffer(GLES20.GL_FRAMEBUFFER, 0);
      transmitSampleBytes();
    } finally {
      readbackBusy.set(false);
    }
  }

  private void transmitSampleBytes() {
    try {
      if (!serviceLiveConnected) {
        ensureLumaSyncServiceBoundOnThread();
      }
      readBuf.rewind();
      readBuf.get(udpBuf, HEADER_BYTES, PIXEL_BYTES);
      udpBuf[5] = (byte) (isHdrVideo ? 1 : 0);
      if (udpSocket == null) {
        initUdpOnReadbackThread();
      }
      if (udpSocket != null && framePacket != null) {
        framePacket.setLength(PACKET_BYTES);
        udpSocket.send(framePacket);
      }
    } catch (Throwable ignored) {
    }
  }

  private void drawAntiAliasedSampleQuad(FloatBuffer texCoords) {
    GLES20.glUseProgram(sampleProgram);
    GLES20.glActiveTexture(GLES20.GL_TEXTURE0);
    GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTexId);
    GLES20.glUniformMatrix4fv(sUTexMatrixLoc, 1, false, texMatrix, 0);

    float invQuarterW = 0.25f / (float) SAMPLE_W;
    float invQuarterH = 0.25f / (float) SAMPLE_H;
    GLES20.glUniform2f(sUSubStepXLoc, texMatrix[0] * invQuarterW, texMatrix[1] * invQuarterW);
    GLES20.glUniform2f(sUSubStepYLoc, texMatrix[4] * invQuarterH, texMatrix[5] * invQuarterH);

    GLES20.glEnableVertexAttribArray(sAPosLoc);
    GLES20.glVertexAttribPointer(sAPosLoc, 2, GLES20.GL_FLOAT, false, 0, quadVertices);

    GLES20.glEnableVertexAttribArray(sATexLoc);
    GLES20.glVertexAttribPointer(sATexLoc, 2, GLES20.GL_FLOAT, false, 0, texCoords);

    GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4);

    GLES20.glDisableVertexAttribArray(sAPosLoc);
    GLES20.glDisableVertexAttribArray(sATexLoc);
  }

  private void drawOesQuad(FloatBuffer texCoords) {
    GLES20.glUseProgram(program);
    GLES20.glActiveTexture(GLES20.GL_TEXTURE0);
    GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTexId);
    GLES20.glUniformMatrix4fv(uTexMatrixLoc, 1, false, texMatrix, 0);

    GLES20.glEnableVertexAttribArray(aPosLoc);
    GLES20.glVertexAttribPointer(aPosLoc, 2, GLES20.GL_FLOAT, false, 0, quadVertices);

    GLES20.glEnableVertexAttribArray(aTexLoc);
    GLES20.glVertexAttribPointer(aTexLoc, 2, GLES20.GL_FLOAT, false, 0, texCoords);

    GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4);

    GLES20.glDisableVertexAttribArray(aPosLoc);
    GLES20.glDisableVertexAttribArray(aTexLoc);
  }

  private static int createProgram(String vsSrc, String fsSrc) {
    int vs = compileShader(GLES20.GL_VERTEX_SHADER, vsSrc);
    int fs = compileShader(GLES20.GL_FRAGMENT_SHADER, fsSrc);
    int prog = GLES20.glCreateProgram();
    GLES20.glAttachShader(prog, vs);
    GLES20.glAttachShader(prog, fs);
    GLES20.glLinkProgram(prog);
    int[] status = new int[1];
    GLES20.glGetProgramiv(prog, GLES20.GL_LINK_STATUS, status, 0);
    GLES20.glDeleteShader(vs);
    GLES20.glDeleteShader(fs);
    if (status[0] != GLES20.GL_TRUE) {
      throw new IllegalStateException("Program link failed");
    }
    return prog;
  }

  private static int compileShader(int type, String src) {
    int sh = GLES20.glCreateShader(type);
    GLES20.glShaderSource(sh, src);
    GLES20.glCompileShader(sh);
    int[] status = new int[1];
    GLES20.glGetShaderiv(sh, GLES20.GL_COMPILE_STATUS, status, 0);
    if (status[0] != GLES20.GL_TRUE) {
      throw new IllegalStateException("Shader compile failed");
    }
    return sh;
  }

  private static FloatBuffer createFloatBuffer(float[] vals) {
    ByteBuffer bb = ByteBuffer.allocateDirect(vals.length * 4).order(ByteOrder.nativeOrder());
    FloatBuffer fb = bb.asFloatBuffer();
    fb.put(vals);
    fb.position(0);
    return fb;
  }
}
