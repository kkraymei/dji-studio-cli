# Workflows, quality and delivery

The CLI supports Python 3.11 or later on Windows and macOS; supply FFmpeg and ffprobe separately. This guide uses synthetic filenames and relative project paths. It does not distribute DJI Studio or other third-party software.

## A hostless FFmpeg spec

```json
{
  "spec_version": 1,
  "backend": "ffmpeg",
  "output_dir": "out",
  "clips": [
    {"id":"a","source":"example.mp4","audio":{"gain_db":-3}},
    {"id":"b","source":"second.mp4","audio":{"gain_db":0}}
  ],
  "timeline": {
    "items":[{"clip":"a","in":0,"out":3},"b"],
    "video":{"encoder":"libx264"},
    "output":"rough.mp4",
    "xml":"rough.xml"
  }
}
```

Use actual local media the user authorizes. `backend=ffmpeg` disallows native stages, DJI raw OSV and draft inputs. `backend=native` requires a native stage for each clip and allows explicitly configured FFmpeg postprocessing. `auto` follows declared stages, including legacy defaults, with no substitution of engines.

```powershell
.\dji-studio.cmd describe --json
.\dji-studio.cmd preview .\workflow.json --loudness --json
.\dji-studio.cmd plan .\workflow.json --json
# After approving the current plan_hash:
.\dji-studio.cmd apply .\workflow.json --approve <plan_hash> --headless --json
.\dji-studio.cmd outputs .\workflow.json --json
```

Preview is read-only and accepts ordinary-media FFmpeg workflows, not native-stage specs. Prior to processing the timeline it is provisional, because audio processing and silence removal may change cuts. Preview optionally measures full source/processed clips, concatenated selected audio and any currently verified rendered timeline separately. `speech_segments` is a compatibility alias for non-silent intervals, not speaker identification or transcription.

Check `execution_backends` when applying, rather than assuming `planned_backends` ran. Recover failed and unprocessed items by planning again and using a still-valid or newly approved hash; do not overwrite existing media. Outputs lists current files, including recorded stage provenance when available. `unverified` distinguishes permission/verification errors, and `missing` lists unavailable current outputs; an incomplete result is not a complete delivery. Timing records the requested cuts, frame-snapped intervals, XML sequence frames and actual rendered frame count, frame rate and duration. The renderer checks decoded frames, output streams and rough-cut audio. This is technical validation, not semantic visual review.

## Delivery packaging

```powershell
.\dji-studio.cmd package picture.mp4 --audio finished-mix.wav -o share.mp4 --json
# Only after approving the preview:
.\dji-studio.cmd package picture.mp4 --audio finished-mix.wav -o share.mp4 --apply --json
```

Accepts one H.264 MP4/MOV picture stream and one duration-matched mono/stereo finished audio stream. Omit `--audio` for a single existing audio stream. The explicit audio parameter replaces rather than mixes. AAC-LC at 48 kHz and 320 kb/s is the default; `--audio-kbps` selects another bitrate. Output cannot overwrite input or an existing file. Video packet hash, decoded frames, stream properties, dimensions and duration are checked before atomic publication, and delivery loudness is measured separately. No new video encoding or musical composition is performed. If the timeline will later be packaged directly, select `libx264` explicitly since the default encoder may produce HEVC.

## Native support

The native backend remains Studio-dependent, including hidden-desktop operation. Prior documented checks covered Studio Windows 1.0.0.25947 and macOS 1.2.45. Studio Windows 1.2.46.36626 and newer releases have not been certified. Version history is advisory; worker identity, environment and UI checks do not prove the success of an actual host export. Use an independently verified host and authorized footage for any actual native acceptance. Raw OSV dual-fisheye stitching, DJI native stabilization, horizon correction and proprietary export behavior are not replaced by FFmpeg effects.

The public regression suite uses synthetic media and mocked hosts, not original camera footage, real user projects, archived diagnostics or licensed third-party application binaries. Do not infer fresh native support from offline tests.
