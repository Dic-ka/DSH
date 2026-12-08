# 陪玩台 · Companion

一个跑在本机的**游戏陪玩台**：能看见你的屏幕、听你说话、用语音回你。
不依赖任何聊天机器人框架，一个 Python 进程 + 一个网页。

- 🖥 **看得见**：整屏或指定窗口截图，交给多模态模型
- 🎙 **听得到**：本地语音识别（SenseVoice），免按键连续对话
- 🔊 **说得出**：Edge TTS 流式合成，首字节约 20ms
- 🖼 **能发图**：拖拽 / 粘贴 / 选择文件
- 🔌 **任何 OpenAI 兼容接口**：DeepSeek、硅基流动、Ollama、vLLM……

## 架构

```
浏览器页面 (127.0.0.1:7861)
   ├── 屏幕预览  ← GET /api/screen
   ├── 按住说话 / 实时语音 ← POST /api/ask (audio)
   └── 设置（捕获窗口 / 语音开关 / 自动观战 / 退出）
                │
          aiohttp 服务端
                ├── 截图：PIL / PrintWindow(指定窗口)
                ├── 语音识别：SenseVoice（可选）
                ├── 对话：OpenAI 兼容 API（看图）
                └── 语音合成：Edge TTS（流式）
```

## 快速开始

### 1. 环境

- Python 3.10+
- ffmpeg（语音输入需要；截图/对话不需要）

```bash
pip install -r requirements.txt
```

语音识别是**可选**的。想用语音输入，再装本地模型：

```bash
pip install funasr_onnx
# 模型目录放到 ./models/sensevoice，或用 stt_model 指定
```

没装也不会报错——只是没有语音输入，文字和截图照常。

### 2. 配置

```bash
cp config.example.json config.json
```

编辑 `config.json`：

```json
{
  "port": 7861,
  "api_base": "https://api.deepseek.com/v1",
  "api_key": "sk-...",
  "model": "deepseek-flash",
  "disable_thinking": true
}
```

也可以全部用环境变量（优先级高于 config.json）：

| 变量 | 对应配置 |
| --- | --- |
| `COMPANION_API_BASE` | `api_base` |
| `COMPANION_API_KEY` | `api_key` |
| `COMPANION_MODEL` | `model` |
| `COMPANION_PORT` | `port` |
| `COMPANION_VOICE` | `voice` |
| `COMPANION_PERSONA` | `persona_file` |
| `COMPANION_FFMPEG` | `ffmpeg` |
| `COMPANION_STT_MODEL` | `stt_model` |

也认 `OPENAI_API_KEY` / `OPENAI_BASE_URL`。

### 3. 人格

把你的角色设定写成 `persona.md`，启动时读进系统提示词。没有就用内置的极简人格兜底。

参考 `persona.example.md`。

### 4. 启动

```bash
python app.py
```

打开 <http://127.0.0.1:7861/>。

Windows 可以双击 `run-windows.cmd`。

## HTTP API

服务只绑 `127.0.0.1`，外部访问不到。DSH 或任何程序都能直接调：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页界面 |
| GET | `/api/health` | 状态：模型是否就绪、人格字数、当前捕获目标 |
| GET | `/api/screen` | 当前画面 JPEG（窗口优先） |
| GET | `/api/windows` | 可捕获的窗口列表 `{hwnd,title,proc,width,height}` |
| GET/POST | `/api/target` | 读取/设置捕获窗口，`{"hwnd": 123}`，0 = 整屏 |
| POST | `/api/ask` | multipart：`text` / `audio` / `image`，返回 `{question,answer,ms}` |
| GET | `/api/tts?text=...` | 流式 mp3（边合成边推） |
| POST | `/api/watch` | 自动观战：画面变化够大才返回一句话，否则 `{skip:true}` |
| POST | `/api/reload` | 重新读取 `persona.md` |
| POST | `/api/shutdown` | 退出服务 |

### 用 curl 调

```bash
# 文字 + 当前屏幕
curl -X POST http://127.0.0.1:7861/api/ask -F "text=看看我屏幕，我在干嘛"

# 发一张图（不截屏）
curl -X POST http://127.0.0.1:7861/api/ask -F "text=这张图里有什么" -F "image=@shot.jpg"

# 指定窗口
curl -X POST http://127.0.0.1:7861/api/target -H "Content-Type: application/json" -d '{"hwnd":123456}'
```

### 在 DSH 里接入

DSH 可以直接把陪玩台当成一个本地能力服务：

- 需要"看屏幕"：`GET /api/screen` 取图，或 `POST /api/ask` 让它结合问题回答
- 需要"说一句"：`GET /api/tts?text=...` 拿音频流
- 需要"换人格"：改 `persona.md` 后 `POST /api/reload`
- 需要"指定窗口"：`GET /api/windows` 列窗口 → `POST /api/target` 选定

## 配置项

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `port` | 7861 | 监听端口（仅 127.0.0.1） |
| `api_base` | DeepSeek | OpenAI 兼容的 base URL |
| `api_key` | — | 密钥 |
| `model` | deepseek-flash | 模型名 |
| `disable_thinking` | true | 传 `thinking:{type:disabled}`，DeepSeek 系有效；其他服务商不认就设 false |
| `voice` | zh-CN-XiaoxiaoNeural | Edge TTS 音色 |
| `screen_max_width` | 1024 | 给模型的截图宽度 |
| `preview_max_width` | 960 | 页面预览宽度 |
| `max_answer_tokens` | 900 | 回答预算；太小会出现空回答（代码会自动重试） |
| `watch_min_gap_sec` | 90 | 自动观战最短间隔 |
| `watch_diff_threshold` | 0.06 | 画面变化阈值，越小越敏感 |
| `history_turns` | 6 | 携带几轮上下文 |
| `persona_file` | persona.md | 人格文件 |
| `stt_model` | — | SenseVoice 模型目录 |
| `ffmpeg` | — | ffmpeg 路径（默认找 PATH） |
| `target_hwnd` | 0 | 记忆的捕获窗口句柄 |

## 性能参考

在 i5-12450H + RTX 3050 上实测：

| 环节 | 耗时 |
| --- | --- |
| 截图 | ~0.1 s |
| 语音转写（SenseVoice） | ~0.6 s |
| 模型回答 | ~1.6 s |
| TTS 首字节 | ~0.02 s |
| **按住说话 → 开口** | **~2.4 s** |

## 已知限制

- **锁屏 = 黑屏**：只能看见解锁后的桌面
- **独占全屏**游戏可能截不到，建议用无边框窗口
- 她看的是**采样帧**，不是连续视频
- 页面只绑 `127.0.0.1`，手机等外部设备访问不到
- 语音识别需要本地模型，首次加载约 7 秒
- `disable_thinking` 是 DeepSeek 专有参数，换服务商要关

## 许可

MIT
