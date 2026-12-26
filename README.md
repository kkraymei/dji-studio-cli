# DJI Studio CLI

通过命令行或 MCP 创建 DJI Studio 草稿、管理导出并恢复中断任务。需要继续剪辑时，可将粗剪时间线交给 Premiere Pro。

Create DJI Studio drafts, manage exports and resume interrupted jobs through the CLI or MCP. Send a rough-cut timeline to Premiere Pro for further editing.

**视频后期 / Video editing** · [Adobe Creative CLI](https://github.com/kkraymei/adobe-creative-cli)  
**配套照片 / Companion stills** · [Sony Imaging Edge CLI](https://github.com/kkraymei/sony-imaging-edge-cli)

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
.\dji-studio.cmd plan "D:\Harbour\shoot.json" --json
```

执行完成后查询当前产物。以下命令只读取结果。  
After execution, list the current outputs. This command is read-only.

```powershell
.\dji-studio.cmd outputs "D:\Harbour\shoot.json" --json
```

## 联动工作流 / From DJI footage to Premiere Pro

1. 在工作流中用 `timeline.xml` 指定 FCP 7 XML 路径。需要可播放的粗剪时，再指定 `timeline.output`。
2. 检查结果中的 `outputs`（媒体）和 `xml`（时间线）。先解决缺失或未通过校验的文件。XML 引用外部媒体，交接时保留文件路径。
3. 在 Premiere 中打开并保存目标工程，按 [Adobe Creative CLI](https://github.com/kkraymei/adobe-creative-cli) 的示例预览 XML 导入。若同场拍摄了 Sony 照片，用 [Sony Imaging Edge CLI](https://github.com/kkraymei/sony-imaging-edge-cli) 显影为 TIFF 或 JPEG，再作为静帧单独导入。

**English**

1. Set `timeline.xml` to the desired FCP 7 XML path. Add `timeline.output` if you also want a playable rough cut.
2. Check `outputs` for media and `xml` for timelines. Resolve missing or unverified files first. The XML references external media, so preserve those paths during handoff.
3. Open and save the target Premiere project. Follow the XML import preview in [Adobe Creative CLI](https://github.com/kkraymei/adobe-creative-cli). For Sony photos from the same shoot, use [Sony Imaging Edge CLI](https://github.com/kkraymei/sony-imaging-edge-cli) to develop TIFFs or JPEGs and import them separately as stills.

---

[第三方许可声明 / Third-party notices](THIRD_PARTY_NOTICES.md)
