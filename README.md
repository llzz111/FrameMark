# 帧级审片打点工具 FrameMark

[![CI](https://github.com/llzz111/FrameMark/actions/workflows/ci.yml/badge.svg)](https://github.com/llzz111/FrameMark/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/llzz111/FrameMark)](https://github.com/llzz111/FrameMark/releases)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue.svg)](LICENSE)

本地离线帧级审片与返修打点工具。播放中点击画面或按 `M` 定格当前帧，就地填写穿帮原因，`Enter` 提交续播；不切窗口、不手敲时间码，视频与语音数据均不离开本机。

![FrameMark 打点界面](https://github.com/llzz111/FrameMark/releases/download/v1.4.0/FrameMark-screenshot.jpg)

<video src="https://github.com/llzz111/FrameMark/releases/download/v1.4.0/FrameMark-demo.mp4" controls muted preload="metadata"></video>

## 功能

- **帧级定位**：以 `frame_no + pts_ms + fingerprint` 为唯一真值，`HH:MM:SS:FF` 仅作展示；按帧号精确抽帧，误差 0 帧。
- **整季批量登记**：目录零复制登记，按需建帧索引；支持 NAS/UNC 与 Win10/11 原生文件夹选择器，剧集自然排序。
- **本机流式语音**：AudioWorklet 采集 16 kHz PCM16，sherpa-onnx Zipformer2 CTC 边说边出字，音频不落盘、不出网。
- **标记与证据**：区间标记与分级证据、单帧单图、导出前证据自愈；编号按时间线统一重排 `P001…`。
- **返修交付**：自包含 HTML（证据图内嵌）、Excel 清单、Premiere XML、EDL、`issues.json`，浏览器原生下载。

## 快速开始

**使用 Windows 成品（无需安装环境）**：下载 Release 中的 `FrameMark_v1.4.0.zip` 并解压，双击 `FrameMark_v1.4.0.exe` 即可运行，自动打开 `http://127.0.0.1:18765/`。exe 需与 `models/`、`licenses/` 同级放置；缺少 `models/` 时语音按钮自动隐藏，其余功能不受影响。

**从源码运行**：

```bash
python -m pip install -r requirements.lock.txt   # 精确复现；也可用 requirements.txt
python tools/download_streaming_model.py   # 可选，启用语音输入
python run.py
```

服务固定绑定 `127.0.0.1:18765`；端口被占用时设置 `FRAME_MARK_PORT`。

**构建 Windows exe**：

```bash
python -m pip install pyinstaller
python -m PyInstaller build.spec --noconfirm
```

## 数据与隐私

| 项目 | 位置 |
|---|---|
| 数据根 | `%LOCALAPPDATA%\FrameMark` |
| 数据库 | `data/review.db` |
| 帧索引 / 证据图 / 导出 | `data/cache/`、`data/evidence/`、`output/` |

视频、索引、打点记录与证据图仅保存在本机，服务只监听回环地址并启用同源与 CSRF 校验。可选环境变量：`FRAME_MARK_PORT`、`FRAME_MARK_DATA`、`FRAME_MARK_FFMPEG`、`FRAME_MARK_STREAM_ASR_MODEL`、`FRAME_MARK_MAX_UPLOAD_MB`。

## 许可

本项目采用 GNU GPLv3 授权，见 `LICENSE`。内置 FFmpeg 9.0.2 为 GPLv3 构建，其对应源码、许可全文与构建说明见 `licenses/FFmpeg-对应源码与构建说明.md` 及 Release 资产；第三方依赖归属见 `THIRD_PARTY_NOTICES.md`。
