# YouTube & B站字幕/音视频批量下载台

一个本机运行的 YouTube 与 B 站批量字幕、视频和音频下载工具，带字幕清洗、队列状态保存和下载进度显示。

## 运行环境

- Python 3.11 或更新版本
- FFmpeg，且 `ffmpeg` 可从命令行调用
- YouTube Cookie 和 B 站 Cookie（需要登录内容时）

## 安装与启动

在项目目录执行：

```powershell
python -m pip install -r requirements.txt
python server.py
```

然后打开 <http://127.0.0.1:8765/>。

默认下载目录为 `D:\youtube`，可在网页中修改。Cookie 和队列状态保存在本机项目目录，不应提交到 GitHub。
