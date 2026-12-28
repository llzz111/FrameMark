# FFmpeg 对应源码与构建说明（GPLv3 合规附件）

本附件对应 FrameMark 内置的 FFmpeg 可执行文件，依据 GPLv3 许可提供对应源码与构建信息。

## 1. 内置二进制的精确标识

执行 `ffmpeg -version` 的实测输出：

```
ffmpeg version 9.0.2-essentials_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers
built with gcc 16.2.0 (Rev3, Built by MSYS2 project)
configuration: --enable-gpl --enable-version3 --enable-static --disable-w32threads --disable-autodetect --enable-cairo --enable-fontconfig --enable-iconv --enable-gnutls --enable-libxml2 --enable-gmp --enable-bzlib --enable-lzma --enable-zlib --enable-libsrt --enable-libssh --enable-libzmq --enable-avisynth --enable-sdl2 --enable-libwebp --enable-libx264 --enable-libx265 --enable-libxvid --enable-libaom --enable-libopenjpeg --enable-libvpx --enable-mediafoundation --enable-libass --enable-libfreetype --enable-libfribidi --enable-libharfbuzz --enable-libvidstab --enable-libvmaf --enable-libzimg --enable-amf --enable-cuda-llvm --enable-cuvid --enable-dxva2 --enable-d3d11va --enable-d3d12va --enable-ffnvcodec --enable-libvpl --enable-nvdec --enable-nvenc --enable-vaapi --enable-openal --enable-libgme --enable-libopenmpt --enable-libmp3lame --enable-libtheora --enable-libvo-amrwbenc --enable-libgsm --enable-libopencore-amrnb --enable-libopus --enable-libspeex --enable-libvorbis --enable-librubberband
libavutil      61.  1.102 / 61.  1.102
libavcodec     63.  1.102 / 63.  1.102
libavformat    63.  1.102 / 63.  1.102
libavdevice    61.  1.102 / 61.  1.102
libavfilter    12.  1.102 / 12.  1.102
libswscale     10.  1.102 / 10.  1.102
libswresample   7.  1.102 /  7.  1.102
```

- 二进制来源：`imageio-ffmpeg` 0.8.2 wheel 内置的 `ffmpeg-win-x86_64-v9.0.2.exe`（原始构建：gyan.dev FFmpeg 9.0.2 essentials_build，[https://www.gyan.dev/ffmpeg/builds/](https://www.gyan.dev/ffmpeg/builds/)）。
- 许可：因启用 `--enable-gpl --enable-version3` 及 GPL 外部库，按 **GPLv3** 分发。

## 2. 对应源码获取方式

| 文件 | 说明 | SHA256 |
|---|---|---|
| `ffmpeg-9.0.2.tar.xz` | FFmpeg 9.0.2 官方完整源码（含 `configure` 与 `COPYING.GPLv3`），来源 [https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz](https://ffmpeg.org/releases/ffmpeg-9.0.2.tar.xz) | `8c3850283eb25fa026482078a04051e0be17347b09ef81a0849bec15a96e002e` |
| `COPYING.GPLv3.txt` | GNU GPL 第 3 版许可全文，来源 [https://www.gnu.org/licenses/gpl-3.0.txt](https://www.gnu.org/licenses/gpl-3.0.txt) | `3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986` |

Release 资产中的 `licenses/ffmpeg-9.0.2.tar.xz` 与 `licenses/COPYING.GPLv3.txt` 分别对应上表两项；源码包解压后可用上述 `configuration` 行复现配置；按 GPLv3 规定，接收者有权获取、修改、重新编译并再分发本软件及其对应源码，且本分发不附加任何禁止再分发或禁止反向工程的限制条款。

## 3. 静态链接的外部库说明

该构建为静态链接，除 FFmpeg 主体外还包含下列启用项对应的外部库。各库上游源码按其官方发布获取，版本以 gyan.dev 9.0.2 essentials_build 构建时采用的依赖为准：

| 启用项 | 库 | 主要许可 | 上游源码 |
|---|---|---|---|
| `--enable-libx264` | x264 | GPLv2+ | https://code.videolan.org/videolan/x264 |
| `--enable-libx265` | x265 | GPLv2+ | https://bitbucket.org/multicoreware/x265_git |
| `--enable-libxvid` | Xvid | GPLv2+ | https://www.xvid.com/ |
| `--enable-libaom` | libaom | BSD-2-Clause | https://aomedia.googlesource.com/aom |
| `--enable-libvpx` | libvpx | BSD-3-Clause | https://chromium.googlesource.com/webm/libvpx |
| `--enable-libass` | libass | ISC | https://github.com/libass/libass |
| `--enable-libfreetype` / `--enable-libfribidi` / `--enable-libharfbuzz` | FreeType / FriBidi / HarfBuzz | FTL / LGPL / MIT | https://freetype.org/ · https://github.com/fribidi/fribidi · https://github.com/harfbuzz/harfbuzz |
| `--enable-libmp3lame` / `--enable-libopus` / `--enable-libvorbis` / `--enable-libspeex` / `--enable-libtheora` | LAME / Opus / Vorbis / Speex / Theora | LGPL / BSD | https://lame.sourceforge.io/ · https://opus-codec.org/ · https://xiph.org/ |
| `--enable-libwebp` / `--enable-libopenjpeg` / `--enable-libzimg` / `--enable-libvmaf` / `--enable-libvidstab` | libwebp / OpenJPEG / zimg / VMAF / vid.stab | BSD / Apache-2.0 / GPL | 各项目官方仓库 |
| `--enable-gnutls` / `--enable-libxml2` / `--enable-libssh` / `--enable-libsrt` / `--enable-libzmq` | GnuTLS / libxml2 / libssh / SRT / ZeroMQ | LGPL / MIT / MPL / BSD | 各项目官方仓库 |

如需用于离线审计或完整再分发的依赖源码镜像，可按上述清单与 `configuration` 行逐项获取；或将内置二进制替换为自备的合规 FFmpeg 构建。

## 4. 替换方式（可选）

本程序通过子进程调用 FFmpeg，未与任何 GPL 库静态链接业务代码。设置环境变量 `FRAME_MARK_FFMPEG` 指向任意合规 FFmpeg 可执行文件即可覆盖内置二进制：

```bat
set FRAME_MARK_FFMPEG=D:\tools\ffmpeg.exe
```

也可改用不含 `--enable-gpl` 的 LGPL 构建；此时 `libx264` 不可用，HEVC 等编码的浏览器代理转码需另行配置编码器。

## 5. 权利与声明

- 本分发方不拥有 FFmpeg 及其第三方依赖库的所有权，相关权利归各自作者所有。
- 本程序自研部分的源码见本仓库，不宣称对 FFmpeg 享有任何权利。
- GPLv3 全文见 `COPYING.GPLv3.txt`；本分发不含任何与 GPLv3 第 6 条相冲突的附加限制。
