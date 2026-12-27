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

## V5.1 shared subtitle inbox

Set the same `ENGLISH_LEARNING_ROOT` environment variable for this process and the translation/learning apps, or create the ignored local file `learning_root.local.json` with `{ "learning_root": "D:/英语素材库" }`. The default is a local `英语素材库` folder under the current user profile. `POST /api/learning-assets/export-subtitles` with `{ "video_id": "...", "title": "...", "platform": "youtube|bilibili" }` copies only the finished SRT files from the configured output folder into `inbox/<content_id>/`. It does not include cookies, queue state, signed URLs, video, or audio. The package is deliberately marked `needs_translation`; its audio language remains unknown/unverified. Inspect `/api/learning-assets/inbox` to see packages.

## V5.1 time-preserving subtitle handoff

Set `ENGLISH_LEARNING_ROOT` to the shared local素材 folder used by the downloader and learner. `GET /api/learning-assets/inbox` lists validated packages. `POST /api/learning-assets/translate` accepts JSON fields `content_id`, `subtitle_relative_path`, `source_language` (`en` or `zh`), `api_url`, `api_key`, and `model` (optional `title`). The API key is request-only and is not stored. The translator owns stable cue IDs and integer millisecond timestamps; the model returns translations only. A package is moved into `ready/` only after every cue ID and translation validates. It writes `cues.jsonl`, `units.jsonl`, bilingual SRT, and `article.ftts.txt` for the existing learner. Imported subtitle packages are marked ready for reading only; original audio remains unverified. Existing trilingual tasks and resume database are separate and unchanged.

## V5.1 time-preserving subtitle handoff

Set `ENGLISH_LEARNING_ROOT` to the shared local素材 folder used by the downloader and learner. `GET /api/learning-assets/inbox` lists validated packages. `POST /api/learning-assets/translate` accepts JSON fields `content_id`, `subtitle_relative_path`, `source_language` (`en` or `zh`), `api_url`, `api_key`, and `model` (optional `title`). The API key is request-only and is not stored. The translator owns stable cue IDs and integer millisecond timestamps; the model returns translations only. A package is moved into `ready/` only after every cue ID and translation validates. It writes `cues.jsonl`, `units.jsonl`, bilingual SRT, and `article.ftts.txt` for the existing learner. Imported subtitle packages are marked ready for reading only; original audio remains unverified. Existing trilingual tasks and resume database are separate and unchanged.

## V5.2 英文原音轨优先

批量下载设置可勾选“优先英文原音轨”。选择器先匹配音轨语言为英文的最佳音频；没有英文音轨时回退到默认最佳音频。任务结果会记录已选音轨的语言和格式标识，素材清单只在 yt-dlp 返回英文语言元数据时标记为已验证。字幕和 Cookie 行为保持原有流程。
