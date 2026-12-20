# Bili Clip Downloader

**B站视频片段下载助手**

> 给一个链接，说一段时间，得到一段视频。
>
> Download exactly the part of a Bilibili video you need.

[下载 v1.1.1 安装包](https://github.com/CrossTheOcean/bili-clip-downloader/releases/download/v1.1.1/bili-clip-downloader-v1.1.1.zip) · [发布说明](https://github.com/CrossTheOcean/bili-clip-downloader/releases/tag/v1.1.1) · [参数和回执](bili-clip-downloader/references/reference.md) · [English](#english) · [MITNC-1.0](LICENSE)

在 WorkBuddy 等支持本地脚本的智能体里，贴上 B 站链接，告诉它你想要哪一段。

> 帮我下载第 2 P 的 03:38 到 05:35。用我能看的最高分辨率，保留原编码。

目标片段长 1 分 57 秒。助手会按需读取视频，保存为 MP4，再检查时长、音轨和画面能否完整解码。你可以在同名 JSON 回执里查看实际规格和传输量。无需先把长视频下载到本地再手动剪辑。

- **知道时间**　可一次指定多个时间段，每段单独保存。
- **只记得一句话**　有带时间的字幕时，可以先找出候选片段，确认后再下载。
- **有画质要求**　可以说“只要标准 1080P，没有就告诉我”。找不到指定规格时会停下来，不会悄悄降档。

支持哔哩哔哩（Bilibili）普通投稿的 BV 号、视频链接、分 P 和 b23.tv 短链。也能截取支持按范围读取的 MP4/MOV/M4V 直链和本地视频。

## 开始使用

1. 准备 Python 3.9 及以上版本、支持 `-fps_mode` 的 FFmpeg 和配套 ffprobe。处理 B 站视频还需要 yt-dlp。确保智能体运行脚本时能找到这些命令。
2. 在支持本地脚本的智能体中导入发布页的 `bili-clip-downloader-v1.1.1.zip`。手动安装时解压，复制包含 [SKILL.md](bili-clip-downloader/SKILL.md) 的整个 `bili-clip-downloader` 文件夹到平台的技能目录。如果已安装旧版 `clip-video`，先把旧目录备份到技能目录之外，再导入新包，避免智能体同时加载两份。
3. 把视频链接或本地文件路径发给智能体，说明要保存的区间。首次安装后，可让智能体报告实际执行的版本号，预期为 `bili-clip-downloader 1.1.1`。

也可以直接使用命令行。以下命令从仓库根目录或安装包解压后的父目录运行。将示例中的输入替换成自己的素材。

```bash
# 检查版本和本机环境
python3 bili-clip-downloader/scripts/clip.py --version
python3 bili-clip-downloader/scripts/selftest.py

# 保存 B 站视频中的一段。将引号中的占位内容换成自己的链接
python3 bili-clip-downloader/scripts/clip.py cut "B站视频链接" --clip 03:38-05:35 --out "视频片段"

# 按字幕定位，给每个候选区间前后各留 5 秒
python3 bili-clip-downloader/scripts/clip.py locate "讲座.srt" --query "陶轮" --pad 5

# 截取两段，分别输出视频和回执
python3 bili-clip-downloader/scripts/clip.py cut "讲座.mp4" --clip 03:38-05:35 --clip 08:10-08:50 --out "视频片段"
```

自检使用临时生成的音视频和本机回环连接，需要 FFmpeg 支持 libx264、AAC 与 lavfi，无需 B 站账号。Windows 可根据环境将 `python3` 换成 `py -3`。

## 如何控制画质和流量

| 需求 | 用法 |
| --- | --- |
| 查看本次能选到的画质和音轨 | `inspect` 列出当前清单。可用 `--video-id` 和 `--audio-id` 指定轨道 |
| 只要标准 1080P | `--exact-size 1080p` 要求 1920×1080 或竖版对应尺寸 |
| 至少达到 1080P 长边门槛 | `--min-size 1080p` 允许更高规格 |
| 先估算传输量 | `plan` 配合 `--clip`。给出 `--speed-kib-s` 后可能只核对清单，真实媒体仍需验证 |
| 限制整次任务的传输量 | `--track-mib 32` 把每条输入轨的上限设为 32 MiB，探测、重试及多段合并计入 |
| 需要更精确的切点，且同意转码 | `--mode precise` 将支持的普通 SDR 素材重新编码为 H.264/AAC |

默认使用 `copy` 保留原编码。选轨依次比较可用分辨率、帧率和同档标称视频码率。不同编码的码率无法直接代表主观画质。若无法满足用户指定的规格，程序会停止并说明原因。

在线截取会读取索引、关键帧及必要的缓冲数据。遇到可恢复的传输或时间异常时，脚本可再取一段稍宽的区间，在本地剪到指定范围。不会自动改为整片下载，但短视频可能因缓冲而读到全部字节。

## 怎样看验收结果

- **文件完整性**　检查轨道、时长和全段解码，记录文件的 SHA-256。多段任务需分别查看 `clips` 和 `failed`。
- **恢复过程**　`method: window` 表示走过备用流程。查看 `steps` 可定位失败步骤。多段的总流量只看最外层 `transfers`。
- **切点偏差**　原编码截取可能保留供解码使用的隐藏画面，也可能在片尾偏差数帧。查看 `video_preroll_s` 和 `boundary_note`。需要彻底移除敏感内容时，应精确转码并人工核对边界。

## 使用边界

只保存有权通过相应渠道取得的素材。不要绕过访问控制，不要提交 Cookie、签名媒体地址、下载日志或私人视频。仅在明确授权时使用站点专用的本地凭据文件。

本版本主要在 macOS 上验证。仅支持代理端解析域名的网络中，可能出现能读取清单、却无法在本机解析媒体服务器地址的情况。遇到此问题请先核对网络环境，不要降低画质或关闭地址安全检查。

## English

**Download exactly the part of a Bilibili video you need.**

Paste a Bilibili link into a compatible agent such as WorkBuddy and tell it which part to save.

> Save 03:38 to 05:35 of part 2 at the highest available resolution. Keep the original codecs.

[Download the v1.1.1 ZIP](https://github.com/CrossTheOcean/bili-clip-downloader/releases/download/v1.1.1/bili-clip-downloader-v1.1.1.zip) and import it into an agent that can run local scripts. You need Python 3.9+, FFmpeg with `-fps_mode`, ffprobe and, for Bilibili, yt-dlp. If you already have `clip-video`, move the old folder outside the agent's skills directory before importing.

The default mode copies the original streams and checks each MP4 by decoding it from start to finish. The JSON report records timing, media properties and a SHA-256 checksum. You can also search timed subtitles, request several clips or specify an exact resolution. Online extraction reads the required ranges, including indexing and keyframe data. A short video may still be read in full. Only save media you have permission to download.

## 许可证

本仓库当前版本的原创代码和配套文档采用 [MITNC-1.0（MIT + NO CLAUDE）](LICENSE)，版权署名为 © 2026 CrossTheOcean。使用、修改、再分发和商用须遵守许可证中的排除条款和声明保留要求。此前按 MIT 发布的 v1.1.1 等历史版本继续适用其原有许可。

本项目调用本机安装的 [yt-dlp](https://github.com/yt-dlp/yt-dlp#licensing) 和 [FFmpeg / ffprobe](https://ffmpeg.org/legal.html)，安装包不含这些工具。它们各自的许可证继续适用。本项目的许可不授予任何视频、音频或字幕的使用权。
