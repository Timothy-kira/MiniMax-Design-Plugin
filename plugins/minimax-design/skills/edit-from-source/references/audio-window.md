# 结构化声音检测与样本级音轨截取

> **重要准则**：对 LLM Agent 而言，**严禁**把一维音频画成波形图或频谱图 PNG 再放大读坐标轴。查人声起止、气口/呼吸声（`breath_or_mouth`）、动作瞬态音效（`transient_sfx`）及静音安全切点（`silence_valleys.best_cut_frame`），一律优先调用结构化 JSON 工具 **`inspect_edit_audio`**（或 `python scripts/edit_cli.py audio "<路径或https>"`）。

## 1. 一键获取毫秒与帧精确的声音事件表（首选）

```text
python -X utf8 -B scripts/edit_cli.py audio "source.mp4"
python -X utf8 -B scripts/edit_cli.py audio "source.mp4" --start-s 3.0 --end-s 8.0 --transcribe
python -X utf8 -B scripts/edit_cli.py audio "source.mp4" --trim-silences
```

返回纯结构化 JSON（`< 0.15s`，0 张临时图片）：
- `speech_spans`：由内置 `silero_vad_v6.onnx`（无 ONNX 环境自动回退多频段频谱语音检测）提取的精确人声区间（含 `start_s`/`end_s`/`start_frame`/`end_frame`）；加 `--transcribe` 同步附带逐词时间戳；
- `non_speech_events`：自动区分台词前后的吸气/唇齿气口（`breath_or_mouth`）、按压/碰撞/脚步等短促动作声（`transient_sfx`）与持续背景乐/底噪（`bgm_or_ambience`）；
- `silence_valleys`：保留全部 `≥ 60ms` 的停顿谷底（绝不盲目桥接吞掉气口），每处直接给出对齐过零点与视频帧边界的 `best_cut_s` 与 `best_cut_frame`。

## 2. 为外部混音提取整数样本帧定长片段

需要将某段音乐或分轨按严格整数样本帧导出为 `.wav` 时，使用内置 `fast_media.py audio-window`（无需手写 `numpy`/`soundfile` 切片脚本）：

```text
python -X utf8 -B scripts/fast_media.py audio-window "source.m4a" "music-window.wav" --start 20 --duration 761/24 --sample-rate 48000 --channels 2
```

测量成片整体响度（LUFS / True Peak）时，可直接运行 `ffmpeg -i delivery.mp4 -af ebur128=peak=true -f null -`。
