# SmartTube LumaSync Automated Builder

Automated upstream-tracking builder for **[yuliskov/SmartTube](https://github.com/yuliskov/SmartTube)** (GPLv3) integrated with **LumaSync** for Android TV:

- **38 Hz Direct OpenGL Frame Bridge (`LumaSyncVideoBridge.java`):** Taps `32×18` RGBA frames asynchronously on a shared background EGL context inside `SimpleExoPlayer` and streams `2,320`-byte packets over `127.0.0.1:21100` UDP to LumaSync.
- **Zero `MediaProjection` / Zero Top-Right Casting Icon:** Renders full 4K/60fps/HDR10 video onto SmartTube's native `SurfaceView` without Android screen sharing.
- **Automatic In-App TV Updates:** Polls `yuliskov/SmartTube` every 6 hours via GitHub Actions, builds signed release APKs whenever a new official SmartTube version drops, and updates `releases/download/latest/smarttube_luma.json` so SmartTube's built-in **Install Update** button works directly from your TV remote.

## License
Upstream SmartTube is licensed under **GPLv3** by `yuliskov`. Patch scripts and `LumaSyncVideoBridge.java` in this repository are distributed under GPLv3.
