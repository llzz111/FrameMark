# 第三方依赖与许可说明

本分发涉及的第三方组件权利归各自作者所有。

| 组件 | 版本 | 许可 | 用途 |
|---|---|---|---|
| Python | 3.13.x | PSF License | 运行时（PyInstaller 打包进 exe） |
| PyInstaller bootloader | 6.22.x | GPLv2 with exception | 启动打包程序，不影响被打包应用许可 |
| Pillow | 13.0.0 | HPND | 证据图拼接、帧标签绘制与 Excel 内嵌图 |
| openpyxl | 3.1.5 | MIT | 导出 Excel 返修清单 |
| imageio-ffmpeg | 0.8.2 | BSD-2-Clause | 提供便携 FFmpeg 二进制路径 |
| FFmpeg (gyan.dev essentials_build) | 9.0.2 | **GPLv3**（`--enable-gpl --enable-version3`） | 逐帧 PTS 索引、精确抽帧、代理片生成 |
| sherpa-onnx | 2.0.4 | Apache-2.0 | 本机离线流式语音识别运行时 |
| sherpa-onnx-streaming-zipformer-ctc-zh-int8-2025-06-30 模型权重 | 2025-06-30 | Apache-2.0 | 外置中文流式语音模型 |
| NumPy | 2.5.5 | BSD-3-Clause | 音频采样数组处理 |

## FFmpeg GPLv3 合规履约

随程序分发的 `ffmpeg.exe` 是启用 GPLv3 的静态构建。对应源码包 `ffmpeg-9.0.2.tar.xz`、GPLv3 全文 `COPYING.GPLv3.txt` 与构建说明由 Release 资产提供，详见 `licenses/FFmpeg-对应源码与构建说明.md`。接收者享有运行、研究、修改、再分发本软件及其对应源码的自由，本分发不附加禁止再分发或禁止反向工程的条款。

程序通过独立子进程调用 FFmpeg，未与任何 GPL 库静态链接业务代码。设置环境变量 `FRAME_MARK_FFMPEG` 可指向自备的合规 FFmpeg 构建。

## 数据处理声明

- 视频、索引、证据图与 SQLite 数据库仅保存在本机 `%LOCALAPPDATA%\FrameMark`（或 `FRAME_MARK_DATA` 指定目录），不上传任何服务器。
- 语音输入由浏览器 WebAudio 采集 16 kHz PCM16 分块，经本地 HTTP 服务送入本机 sherpa-onnx 模型流式识别，音频不落盘、不上传；识别结果仅写入穿帮原因文本框。
- 服务仅绑定 `127.0.0.1` 本地回环地址，并启用同源 Origin / CSRF 校验。
