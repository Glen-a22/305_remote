# 测试夹具

`h264_320x180.json` 是一段**真实 H.264/AVCC**码流（不是手工伪造），用于验证操作端
`车端 WS → 本项目 → 浏览器 WebCodecs` 的解码路径。真车用的就是 H.264，而假车端默认的
MJPEG 只覆盖了"帧转发"这一段，覆盖不到 `VideoDecoder.configure(description=avcc)`。

## 内容

| 字段 | 说明 |
| --- | --- |
| `codec` | `avc1.42001f`（Baseline 3.1） |
| `width`/`height`/`fps` | 320×180@30 |
| `avcc` | base64 的 AVCDecoderConfigurationRecord（含 SPS/PPS） |
| `frames[]` | `{type: key\|delta, ts, data}`，`data` 为 base64 的 AVCC 帧 |

## 怎么生成的

用 Edge 的 WebCodecs `VideoEncoder` 编码 40 帧画布内容（`avc.format = "avc"`，
`keyFrame` 每 30 帧一次），通过 DevTools Protocol 取回 `metadata.decoderConfig.description`
与每帧 `EncodedVideoChunk`：

```js
const enc = new VideoEncoder({ output: (chunk, meta) => { /* 收集 meta.decoderConfig.description 与 chunk */ } });
enc.configure({ codec:'avc1.42001f', width:320, height:180, bitrate:600000, framerate:30,
                avc:{format:'avc'}, latencyMode:'realtime' });
enc.encode(new VideoFrame(canvas, {timestamp: i*33333}), {keyFrame: i === 0});
await enc.flush();
```

## 怎么用

```bat
python tools\mock_vehicle.py --video-fixture tests\fixtures\h264_320x180.json
python -m rdhost --config config\mock.yaml
```

浏览器打开 `http://127.0.0.1:7100/`，右侧「会话 → 视频」应显示 `320x180 avc1.42001f`，
画面中出现 "H264 FIXTURE 00x" 与移动的色块；`请求关键帧` 会从夹具首帧（IDR）重播。
