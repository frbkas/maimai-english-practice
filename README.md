# 学英语（English Practice）

面向 MaiBot 的英语陪练插件。无需记命令，用自然语言告诉 Bot 想练英语即可进入陪练模式，聊完随时退出；支持逐轮动态难度调节、先纠错再回复、多语音后端自动适配，以及 WebUI 练习日历与近期英语水平分析（24 小时 / 3 天 / 7 天自适应）。

## 主要功能

- **自然语言开关**：说“陪我练会儿英语 / 用英文聊天”自动进入英语模式；说“今天不练了 / 恢复正常聊天”退出，退出后会保留当前会话已校准的难度，下次无缝延续。
- **1–10 连续动态难度**：按会话记录当前难度（默认 `4.0 / 10`），前 2 轮快速校准（最多 ±2.0），之后随对话自然小步浮动（±1.0）。
- **先纠错，再对话**：检测到对方英文有语法、用词或拼写错误时，先单独发送正确的英文句子，再发送正常英文回复；开启语音时会把纠错句与正文合并成一条语音朗读。
- **多语音后端自动适配**：
  - `auto`（默认）：优先自动识别已安装的语音插件（原生适配大肥鱼 TTS、麦麦 TTS 等），其次使用 MaiBot 内置语音合成，均未配置时自动降级为纯文字。
  - 支持单独指定英语学习音色、语速倍率（0.5–2.0）、是否同时发送文字。
- **跳过 Replyer 直发模式**：默认跳过 Replyer 与表达选择，由 Planner 直接输出英文正文交给 `english_say` 发送，减少中式转述与额外延迟；遇到主动任务或内置语音合成时自动兼容回退到 `reply` 链路。
- **WebUI「学英语 · 英语水平」面板**：纯原生零依赖界面，支持多会话切换、一键开关英语模式、手动微调/重置难度、10 格分段进度条、原生月历打卡、SVG 难度成长曲线，以及按需生成的近期英语水平分析（24 小时 / 3 天 / 7 天自适应）。

## 安装方式

1. 将本仓库克隆或下载解压到 MaiBot 的 `plugins/` 目录（例如 `plugins/english_practice`）：

   ```bash
   git clone https://github.com/frbkas/maimai-english-practice.git
   ```

2. 重启或重载 MaiBot 插件；首次加载会自动生成 `config.toml`，字段示例见 [config.example.toml](config.example.toml)。
3. 在聊天里发送“陪我练会儿英语”或“用英文聊天”即可开启，发送“今天不练了”或“恢复正常聊天”退出。

## 语音插件适配说明

- **大肥鱼 TTS (`dafeiyu.tts`)**：原生适配音色列表、语速倍率与 `with_text` 控制。
- **麦麦 TTS (`maimai-tts`)**：支持 `tts_simple` / `tts_advanced` 音频引用分块读取，由本插件统一发送文字与语音。
- **声明 `language` 能力的插件（如 Breeze）**：自动传 `language="en"` 并清空中文语气描述，避免影响英文发音。
- **MaiBot 内置语音合成**：`voice_backend = "auto"`（未装语音插件）或 `"builtin"` 时自动切回标准 `reply` 链路并附带 `attach_voice`。
- **无可用语音后端**：自动降级为纯文字陪练，不影响正常对话。

## 配置说明

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 是否启用学英语插件 |
| `skip_replyer` | `true` | 跳过 Replyer 由 `english_say` 直发；使用内置语音合成时自动走 `reply` 链路 |
| `voice_backend` | `"auto"` | 语音方式：`auto`（自动）/ `off`（只发文字）/ `builtin`（内置语音合成）/ `plugin`（语音插件 API） |
| `voice_api` | `""` | 指定语音插件 API 全名（如 `dafeiyu.tts.speak`），留空自动选择 |
| `voice` | `"follow"` | 英语学习专用音色，`follow` 表示跟随语音插件默认音色 |
| `speed` | `1.0` | 英语语音语速倍率（0.5–2.0），仅对声明支持语速参数的语音插件生效 |
| `voice_with_text` | `true` | 开启时先发文字再发语音；关闭时正常只发语音（有纠错时仍会先发纠错句文字） |
| `correct_first` | `true` | 英文有错时是否先单独发送纠正句 |
| `voice_api_kind` | `"auto"` | 高级项：一般保持默认；接入未知第三方语音插件时可手动指定 `send` 或 `synth` |
| `voice_api_args` | `""` | 高级项：一般留空；接入参数名不同的未知语音插件时覆盖映射（如 `instruct=style_hint, voice=voice_id`） |

## 运行要求

- MaiBot `>= 1.4.8`（`maibot_sdk >= 2.23.0`）
- 权限能力：`api.list`、`api.call`、`send.custom`、`send.text`、`message.get_by_time_in_chat`、`llm.generate`

## 运行测试

```bash
python -m unittest discover -s tests -v
```

无需安装额外第三方测试依赖；未安装 `maibot_sdk` 的环境中会自动注入轻量 stub。

## 开源许可

MIT License。WebUI 采用纯原生 HTML / CSS / SVG 实现，无第三方前端库依赖。
