# 按样本试听和测量音轨

对白、现场声和配乐的流或分轨文件由工程的 `sources` 和 `timeline.audio` 确定。先将成片反馈的时间换算到该源轨，计入素材入点、音画偏移和变速。用本段实际使用的采样率，将入点和出点分别换算为整数样本帧，区间取左闭右开。混合在同一流里的人声和音乐，需要先从源片分离，选音轨只能选择已有的流。

## 为混音提取定长片段

从源轨第一个解码样本计时，传入工程核准的入点、混音采样率和声道数。下例在 44.1 kHz 立体声中取 761 帧、24 fps 的画面时长，精确输出 1,398,338 个样本帧。多个轨道必须共享一个已确定的样本数时，用 `--samples` 直接传入该数量。音轨用 `--stream` 指定容器流索引，省略时取第一条音轨。

```text
python -X utf8 -B scripts/fast_media.py audio-window "source.m4a" "music-window.wav" --start 20 --duration 761/24 --sample-rate 44100 --channels 2
```

工具将入点和时长各自按最接近的样本帧量化，恰好半个样本帧时向上取整，然后依整数样本边界裁切已解码的音轨。返回记录包含入点样本和实际样本数。源轨确实过短时会报告缺少的样本数量，便于根据工程决定调整区间或为该轨补静音。

## 已有 WAV 分轨

反复检查局部对白、脚步、付款声或 BGM 转场时，直接定位到源 PCM 的第一帧，只读取本次区间。下面示例从已确认的 44.1 kHz 立体声分轨试听 6.580–10.125 秒，同时计算这段的均方根电平和采样峰值。

```python
import math

import numpy as np
import soundfile as sf

with sf.SoundFile("track.wav") as track:
    rate = track.samplerate
    start = round(6.580 * rate)
    stop = round(10.125 * rate)
    track.seek(start)
    pcm = track.read(stop - start, dtype="float32", always_2d=True)
    if len(pcm) != stop - start:
        raise ValueError("The requested window extends beyond the track")

def db(amplitude):
    return 20 * math.log10(amplitude) if amplitude else -math.inf

rms = math.sqrt(np.mean(np.square(pcm, dtype=np.float64)))
peak = np.max(np.abs(pcm))
print("RMS dBFS", db(rms), "sample peak dBFS", db(peak))
sf.write("audition.wav", pcm, rate, subtype="FLOAT")
```

同一段需要 LUFS 或真峰值时，可把这一小段 PCM 交给 `ffmpeg -i audition.wav -af ebur128=peak=true -f null -`。响度门限和时间窗按本次实际测量范围生效。整片交付响度仍测完整成片。

## 源片只有压缩音轨

只试听一两处时，先在输入侧提前定位一小段，再从已解码样本中截出目标区间。下例针对时间起点为零、48 kHz 的 AAC 第一条音轨，目标是 51.710–53.835 秒。提前到 49.710 秒开始解码，丢弃 96,000 帧预卷，再保留 102,000 帧。

```text
ffmpeg -ss 49.710 -i source.m4a -map 0:a:0 -vn -sn -dn -af "atrim=start_sample=96000:end_sample=198000" -c:a pcm_f32le audition.wav
```

预卷长度取决于编码、容器索引和 seek 精度。首次遇到新格式或源轨起点有偏移时，把同一区间与连续解码的结果比对样本数及波形；有偏差就从连续解码 PCM 定位。需要补帧、唇同步、精确接词时以已核验的样本为准。

同一源轨要反复比多个音量版本时，可以按原采样率和声道一次解码为浮点 PCM，再按上面的 WAV 方法选区间。复用时核对工程中的源文件指纹和流索引。可重建的工作音轨登记到本集 `cleanup.intermediates`，已交付或跨集共用的分轨按工程保留。

```text
ffmpeg -i source.m4a -map 0:a:0 -vn -sn -dn -c:a pcm_f32le working-track.wav
```
