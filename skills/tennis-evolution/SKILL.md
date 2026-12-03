---
name: tennis-evolution
description: Turn a long tennis recording into a highlight reel with hit count / timestamp / optional venue labels; use when the user wants the longest rallies cut from a tennis or racket-sport video. 把长网球录像剪成带角标的精彩集锦。当用户给出网球/球类训练录像并说「剪出最长的几个回合」「做成精彩集锦」「加拍数/时间角标」「把长视频里的有效回合挑出来」时必须使用。覆盖：内置本地音频回合检测（瞬态包络默认零额外依赖，可选 librosa）、高光列表解析与排序、关键帧无损切片、单次重编码拼接、HDR 竖屏处理、角标烧录、自检与 manifest。
---

# tennis-evolution

把「一两小时的原片 + 高光列表（或本地音频自动检测）」变成「几条无损片段 + 带角标的合集 + 可审计的 manifest」。

## 何时使用

- 用户给出一段网球（或其他球类）长时间录制，要求剪出高光/回合/最长的几次拉锯；
- 用户要求给视频加上「拍数 / 地点 / 时间」角标；
- 用户已有 sliceapp 之类的击球列表，想批量落地成品；
- 需要可复现、可自检的剪辑流水线（不允许"看着差不多"就交付）。

## 前置检查

1. `ffmpeg -version`、`ffprobe -version` 可用；缺失则先安装（macOS `brew install ffmpeg`，Debian `apt install ffmpeg fonts-noto-cjk`）。
2. `tennis-evolution --version` 可执行；否则 `pipx install tennis-evolution` 或用仓库源码 `pip install -e .`。
3. 中文字体存在（macOS 自带 Hiragino Sans GB；Linux 需 `fonts-noto-cjk`）。缺失时角标会报错并给出安装提示。

## 标准流程

```bash
# 1. 看清素材（旋转、HDR、音轨、录制时间）
tennis-evolution probe RAW.MOV

# 2. 如果用户只给了检测结果文本，先确认排序与选择；没有列表则先跑本地音频检测
tennis-evolution highlights highlights.txt --top 5 --sort hits
# 或（默认瞬态检测，无需额外 Python 依赖）：
tennis-evolution detect RAW.MOV --top 5 --out detected.json

# 3. 全流程：无损切片 + 无角标合集 + 带角标合集 + 自检（默认不写地点；如需地点再传 --place）
tennis-evolution all RAW.MOV \
  --highlights highlights.txt \
  --top 5 --sort hits \
  --timezone Asia/Shanghai \
  --outdir out
# 无列表直接一步检测并出片：
# tennis-evolution all RAW.MOV --detect --top 5 --timezone Asia/Shanghai --outdir out

# 4. 读 manifest 决策
python3 -c "import json;m=json.load(open('out/manifest.json'));print(m['ok']);print(json.dumps(m['reels'],indent=2))"
```

只做其中一步时：

- 只做本地音频回合检测：`tennis-evolution detect RAW.MOV --top 5 --out detected.json`（可选 `--backend librosa`、`--adaptive-gap`、`--eval ref.txt`）
- 只要无损片段：`tennis-evolution cut RAW.MOV --highlights h.txt --top 5 --outdir clips/`
- 只要合集：`tennis-evolution reel RAW.MOV --highlights h.txt --out reel.mp4`
- 交付前复检：`tennis-evolution verify out/reel_labeled.mp4`
- 给用户一个本机网页自己上手：`tennis-evolution web --open`（默认 `http://127.0.0.1:8787`，
  只监听本机；页面里可直接体验 demo、选片源、一键音频自动检测、看实时进度、下载产物。素材不出本机。）

## 走 MCP 时（推荐）

若当前 Agent 已接入 `tennis-evolution` MCP server，优先用工具而不是拼命令：
`probe_video` → `rank_highlights`（或无列表时先 `detect_rallies` 把候选回合给用户确认）→ `start_highlight_reel`（支持传列表或 `detect=true`）→ 每 20–30 秒 `get_job`
→ `status == done` 且 `ok == true` 才交付。失败时把 `error` / `log_tail` 里的错误如实转述。

## 免费版限制（如实告知用户）

- 免费版每次最多保留 5 段回合，角标合集右下角有小水印；用户要更多段数或去水印时，告诉他 Pro 是一次性 $19 / ¥138，
  购买页 https://tennis-evolution.pages.dev/#pricing ；拿到 `te1.…` 后运行 `tennis-evolution license activate <KEY>`
  （或 MCP 的 `activate_license`）。
- 不要尝试绕过限制，也不要替用户付款。

## 输入格式

- sliceapp 文本：`27:14 - 28:08  Long rally (40 hits)`（表头/注释自动忽略）；
- JSON：`{"segments":[{"start":"27:14","end":"28:08","hits":40}]}`。

缺拍数也能跑（角标只显示地点与时间）。`--sort hits|duration|start` 控制选片逻辑：
默认 `hits`（拍数多优先，其次时长，最后时间），保证"最长回合"稳定排第一。

## 必须遵守的规则

1. **不要用 `concat -c copy` 拼合集**。本项目实测会产生 1 秒音画偏移、`Non-monotonic DTS`、HEVC 跨段参考帧断裂；
   合集一律用 `reel`/`all`（trim + concat + 单次编码）。若用户坚持无损拼接，用 `tennis-evolution concat`
   并如实转达它报告的警告，不要声称成功。
2. **切片保持 `-c copy`**。不要为了"精确到毫秒"去重编码切片；关键帧对齐 + `--lead/--tail` 已足够。
3. **HDR 源片必须显式传色彩参数**（工具已自动完成）。若改用其他命令，务必带
   `-color_primaries bt2020 -color_trc arib-std-b67 -colorspace bt2020nc`，否则成品发灰。
4. **竖屏素材**默认把旋转烧进画面；用户明确要求保留元数据时加 `--keep-rotation`。
5. **交付前看 `manifest.json` 的 `ok`**。为 false 时按 `verification` 里失败的条目排查，不要直接交付。

## 验收标准

- `all` 退出码 0，`manifest.ok == true`；
- 每条 clip 是 `-c copy` 产物（`ffprobe` 显示与源片相同 codec/pix_fmt）；
- 合集音视频 `start_time` 均为 0，时长等于各片段之和（±0.8 s）；
- 全片解码零错误；
- 角标内容与用户给的地点/时区一致，拍数与列表一致。

## 常见故障对照

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 成品画面发灰 | 丢了 HDR 色彩标签 | 用 `reel/all`（自动带标签），不要手搓 ffmpeg |
| 音画不同步 | `concat -c copy` | 改用 `reel/all` |
| 切点花屏 | 切在 GOP 中间 | 让工具对齐关键帧（默认行为） |
| `drawtext` 不存在 | ffmpeg 无 freetype | 本工具用 Pillow overlay，无需 drawtext |
| 切片无声音 | 选错音轨（iPhone 空间音频） | `probe` 看音轨，必要时 `--audio-stream <index>` |
| 角标中文变方块 | 缺 CJK 字体 | 装 `fonts-noto-cjk` 或 `--font/--font-bold` 指定 |
| 钟点不对 | 源片无 `creation_time` 或时区错 | 传 `--timezone`；无创建时间时工具退回文件时间并告警 |

## 交付

回复里给出：成品绝对路径、时长/分辨率/码率、每个片段的拍数与片源时间点、`manifest.json` 路径。
需要二次编辑时，把 `out/clips/` 与 `out/labels/` 一并交付（角标 PNG 可复用）。
