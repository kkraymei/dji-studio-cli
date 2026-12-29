# DJI Studio CLI

**从全景素材到可继续剪辑的 Premiere 时间线。** 用 CLI 或 MCP 创建 DJI Studio 草稿、管理导出，任务中断后续跑。处理普通视频时可以只用 FFmpeg。

Create DJI Studio drafts, resume interrupted exports and hand off an editable FCP 7 XML timeline to Premiere Pro. Use FFmpeg for standard video or footage you have already stitched.

[下载 / Releases](https://github.com/kkraymei/dji-studio-cli/releases/latest) · [工作流示例 / JSON](docs/workflows.md) · [MCP 配置](docs/mcp.md)

**关联项目 / Related CLIs** · [Adobe Creative CLI](https://github.com/kkraymei/adobe-creative-cli) · [Sony Imaging Edge CLI](https://github.com/kkraymei/sony-imaging-edge-cli) · [Affinity Creative CLI](https://github.com/kkraymei/affinity-creative-cli)

![原始 OSV 先用 DJI Studio 拼接，普通视频可用 FFmpeg 粗剪并把 XML 和媒体交给 Premiere。Example paths for OSV and standard video.](docs/overview.svg)

## 安装与预览 / Get started

在 Windows 或 macOS 上准备 **Python 3.11+**。从 [v1.0.0 发行页](https://github.com/kkraymei/dji-studio-cli/releases/latest) 选择便携 ZIP（含启动脚本）或 Python wheel，下载后可用 `SHA256SUMS.txt` 核对。FFmpeg 和 ffprobe 需自行安装。原始 OSV 拼接还需要 DJI Studio。

Choose the portable archive for launcher scripts or the wheel for a Python environment. Install FFmpeg and ffprobe separately. DJI Studio is required for native stages. The Windows examples below use the portable folder. On macOS use `./dji-studio`.

- **检查素材** · 从[双片段 JSON 示例](docs/workflows.md)开始，替换为自己的文件，保存为 `shoot.json`。用 `preview --loudness` 分别检查整段和选段响度。
- **确认计划** · 预览切点、输出目录和后端，重新规划后用当前的 `plan_hash` 审批。原生步骤遇到不兼容环境时不会自动切换引擎。
- **交付成片** · `outputs` 区分缺失、待核验和已验证的产物。CLI 的 `package` 可复用 H.264 视频轨并接入等长混音，输出 MP4，无需重新编码视频。

## 选择处理方式 / Choose a processing path

| 素材 / Source | 工具 / Tool | 适用场景 / Use |
| --- | --- | --- |
| DJI OSV | DJI Studio | 原生全景拼接，需要安装 Studio / Native panorama stitching requires Studio |
| 普通视频 / Standard video | FFmpeg + ffprobe | 特效、音频和粗剪 / Effects, audio and rough cuts |

FFmpeg 可处理已经拼接的视频。原始 OSV 须先走 DJI Studio 原生流程。
FFmpeg can process stitched footage. Use DJI Studio first for raw OSV files.

## 规划与检查 / Plan and inspect

Windows 示例，假设已有 UTF-8 工作流文件 `shoot.json`。先检查环境并预览计划。核对片段、输出位置和 `plan_hash` 后再批准执行。

Windows example using an existing UTF-8 workflow file named `shoot.json`. Check the environment and preview the plan. Review the clips, destinations and `plan_hash` before approving a run.

```powershell
.\dji-studio.cmd doctor --json
.\dji-studio.cmd preview ".\shoot.json" --loudness --json
.\dji-studio.cmd plan ".\shoot.json" --json
```

执行完成后查询当前产物。以下命令只读取结果。
After execution, list the current outputs. This command is read-only.

```powershell
.\dji-studio.cmd outputs ".\shoot.json" --json
```

## 联动工作流 / From DJI footage to Premiere Pro

1. 在工作流中用 `timeline.xml` 指定 FCP 7 XML 路径。需要可播放的粗剪时，再指定 `timeline.output`。
2. 检查结果中的 `outputs`（媒体）和 `xml`（时间线）。先解决缺失或未通过校验的文件。XML 引用外部媒体，交接时保留文件路径。
3. 在 Premiere 中打开并保存目标工程，按 [Adobe Creative CLI](https://github.com/kkraymei/adobe-creative-cli) 的示例预览 XML 导入。若同场拍摄了 Sony 照片，用 [Sony Imaging Edge CLI](https://github.com/kkraymei/sony-imaging-edge-cli) 显影为 TIFF 或 JPEG，再作为静帧单独导入。
4. 在 Windows 上制作片头或封面时，可用 [Affinity Creative CLI](https://github.com/kkraymei/affinity-creative-cli) 生成 SVG 色板，在 Affinity 中完成设计并导出 PNG，再将 PNG 单独导入 Premiere。

**English**

1. Set `timeline.xml` to the desired FCP 7 XML path. Add `timeline.output` if you also want a playable rough cut.
2. Check `outputs` for media and `xml` for timelines. Resolve missing or unverified files first. The XML references external media, so preserve those paths during handoff.
3. Open and save the target Premiere project. Follow the XML import preview in [Adobe Creative CLI](https://github.com/kkraymei/adobe-creative-cli). For Sony photos from the same shoot, use [Sony Imaging Edge CLI](https://github.com/kkraymei/sony-imaging-edge-cli) to develop TIFFs or JPEGs and import them separately as stills.
4. For a title card or cover on Windows, use [Affinity Creative CLI](https://github.com/kkraymei/affinity-creative-cli) to generate an SVG palette. Design the card in Affinity, export a PNG and import it into Premiere as a still.

---

[第三方许可声明 / Third-party notices](THIRD_PARTY_NOTICES.md)

## v1.0.0 后端与输出验证 / Backends and output checks

Python 3.11+, FFmpeg and ffprobe are required for silent media workflows. Optional NumPy enables panorama level estimation. DJI Studio is required only for native stages; install it independently. This release does not redistribute Studio, FFmpeg, or media.

```powershell
.\dji-studio.cmd --version
.\dji-studio.cmd describe --json
.\dji-studio.cmd preview .\shoot.json --loudness --json
.\dji-studio.cmd plan .\shoot.json --json
# Only apply after confirming the exact current plan_hash:
.\dji-studio.cmd apply .\shoot.json --approve <plan_hash> --headless --json
.\dji-studio.cmd outputs .\shoot.json --json
```

On macOS use `./dji-studio` in place of the Windows launcher. A Python wheel is also available; use `dji-studio` after installing it into a Python environment.

### Routing and evidence / 后端与验证边界

- `spec.backend`: `auto` follows the declared stages; `native` requires a DJI stage for every clip; `ffmpeg` forbids DJI stages, raw OSV and drafts. There is **no automatic engine fallback**. FFmpeg panorama effects require already stitched footage; its stabilization and horizon estimates are not DJI native stabilization, calibration, optical stitching or a substitute for an unknown native function.
- `describe` does not inspect Studio or drafts. `doctor` augments the capability contract with installed-host and runtime checks. Native mode uses Studio through its desktop UI; even hidden-desktop mode is not truly hostless. Historical validation covered Windows Studio 1.0.0.25947 and macOS Studio 1.2.45. Windows 1.2.46.36626 and other newer builds are **not certified**; version history is informational, never a guarantee of compatibility. Worker/layout/tool checks can reject an incompatible environment but do not constitute an actual export test. No native OSV stitching, stabilization, horizon correction or full native export has been freshly verified for this release.
- `preview --loudness` reports a provisional rough cut before processing and verified clip-based cuts after processing. It reports full-clip and selected audio separately, and the actual rendered rough-cut loudness where available. Non-silence is not speech recognition. Full-clip measurements are not a final mix; true-peak warnings are surfaced without automatically altering gain.
- `spec_hash` identifies the JSON content; only **the current `plan_hash`** authorizes execution. `outputs` separates unverified records from missing outputs and never passes unverified outputs to another CLI. Check stage/backend provenance, actual decoded frame counts, frame timing, XML bounds and failure/recovery information; a verified artifact does not imply correct visual semantics.
- `package` previews by default and writes only on explicit `--apply`; it stream-copies one H.264 picture track, optionally replaces its audio with a duration-matched finished mono/stereo mix, and publishes AAC-LC/MP4 only after verification. It does not mix music or encode the video again. It will not overwrite existing files.

v1.0.0 提供真正无需宿主的 FFmpeg 粗剪预览、静默效果/音频/时间线及 H.264/AAC 封装。DJI 原生导出仍依赖宿主，Windows 新版 1.2.46.36626 尚未认证，不能以版本探测、自动回归或 FFmpeg 近似效果代替原生 OSV、拼接、防抖、校平的实机验证。审批只能使用当前计划哈希，源不可核验的文件不会被当作已验证产物。

See [Workflow and delivery guide](docs/workflows.md) and [MCP setup](docs/mcp.md). The shared updater is distributed in the portable source bundle and source distribution, for explicitly configured trusted feeds; it is not bundled in the Python wheel. No signed production feed is configured by this release. Automatic update checks are opt-in.
