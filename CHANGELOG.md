# 更新日志

## v1.6.7

### 语音语气与稳定性优化
- 英语模式下统一提示词与工具描述使用简短英文描述轻度语气或节奏（不写年龄、口音、音色或强表演词）；对声明 `language` 能力的语音插件保留纯英文语气透传，仅拦截含中文的语气描述以防串味。
- 支持语音插件通过通用 `metadata.audio_tags` / `audio_tags_strip` 声明声音事件标签：有声明时自动注入提示词，并在发送给用户的聊天文字里剥离标签、传给语音接口的文本中保留标签。
- 收窄语音参数不兼容重试判定（移除宽泛的 `speed` / `参数` 子串匹配），且在接口已返回 `sent_voice=True` 或 `sent_text=True` 时绝不重复重试。
- 修复部分已声明 `supports` 的语音插件在群聊场景丢失 `scope` 传递的问题；补齐 33 项单元测试。

## v1.6.6

### 体验与视觉
- 图标更换为 Q 版麦麦学英语插画（`assets/icon.png`，512×512 透明 PNG）。
- WebUI 会话下拉框与顶部标签改为显示群名或好友昵称，并新增当前语音状态徽章。
- WebUI 首次无记录时在顶部展示「3 步开始」引导卡片，并说明群聊整群生效与退出方式。
- 自动从旧插件目录 `data/plugins/english.practice` 复制迁移练习数据（只复制不删除旧文件）。
- 设置项去掉 Replyer 等内部术语（`skip_replyer` 默认改为 `false`，显示为「英文直发模式（进阶）」），优先走 MaiBot 标准回复链路以兼容表情包、引用回复、人设润色及 `@ReplyExtension` 等生态插件，并保留为可选提速开关；同时优化报告失败提示。
- 修复标准回复链路下 `voice_backend = "auto"` 未探测到公开语音 API 时误禁 `@ReplyExtension` 语音扩展的问题。
- 适配 `WhiteCloudOL.maimai-tts-plugin` 的 `tts_voices` 预设音色拉取（合并 `saved` 与 `preset`），避免未收藏音色时音色下拉为空。
- 修复首次聊天前误报未检测到 MaiBot 内置语音合成的问题。
- 重写并润色 `README.md`，突出核心特点与零门槛上手说明。
- 插件名称更新为「和麦麦一起学英语」，同步更新 WebUI 标题、文档与提示文案。
- 修复 `WhiteCloudOL.maimai-tts-plugin` 默认走 `output="audio"` 丢失 QQ SILK 转码的问题（默认改走 `output="send"`；显式 `synth` 时 `tts_advanced` 带 `delivery_format="silk"`），补充 `tts_advanced` 语速参数自动回退原速、`tts_voices` 合并账号音色与嵌套 `send` 回执校验。
- 登记 `WhiteCloudOL.maimai-tts-plugin` 的 `voice_reply` 与 `probability_tts` 回复扩展并在 `plugin` / `builtin` / 显式 `off` 模式下剥离冲突参数；修复补发语音等待超时后仍盲发的问题，避免双语音。
- 修复默认标准回复链路下主动任务识别失效导致的误打卡、误纠错与难度推进问题；补充冷启动 API 探测、`supports_language` 语气清空与首段引用标记 `quote_previous` 保留。
- 修复跨多日报告时间戳缺少日期、重复点击生成分析反复拉偏难度，以及 WebUI 暗色模式下原生下拉弹窗配色、空白报告卡与 `runAction` 轮询竞态。
- 修复测试套件在真实 `maibot_sdk` 环境下注入 `ctx` 失败的问题，并补齐回归测试。
- 从文档与面向用户的提示中移除本地私有插件引用。
- 通用语音 API 调用层改为动态读取接口版本号、对未知插件默认只传最小必需参数（不再盲传 `scope` / `instruct`），并修复 `base64` 大小写识别与 `is_*` 状态接口过滤；遇到 `TypeError` 或参数不兼容时自动依次回退原速与最小参数重试。

## v1.6.5

### 新功能与体验
- 自然语言进入/退出英语陪练模式，按会话持久化 1–10 连续动态难度与练习打卡记录。
- 支持先纠错再对话、跳过 Replyer 的 `english_say` 直发链路与主动任务自动回退 `reply`。
- 自动适配第三方语音插件 API（如麦麦多平台TTS语音及声明 `language` 能力的插件）与 MaiBot 内置语音合成，无可用后端时降级为纯文字。
- 提供纯原生零依赖 WebUI「学英语 · 英语水平」面板：多会话切换、一键开关陪练、难度微调/重置、月历打卡、SVG 成长曲线与近期英语水平分析（24 小时 / 3 天 / 7 天自适应）。

### 代码审视修复与重构
- 修复主动任务状态未清除、主动轮错误剪枝 `reply` 历史、以及 `_is_proactive_turn` 未重置自发消息状态的问题。
- 直发路径 `handle_english_say` 补齐 `supports_language` 语气清空逻辑，并统一经 `normalize_result_payload` 兼容多种返回外壳。
- 修复 Replyer 补发语音并发覆盖未取消旧任务、以及文字发送失败仍误播语音的竞态。
- 将报告忙碌状态、提示与错误按 `stream_id` 隔离，避免多会话切换串台；兼容 Markdown 包裹的评分行解析。
- 统一三态内置语音探测与 `_skip_replyer` 逻辑，消除无内置 TTS 时的状态分裂；补充冷启动 API 列表按需探测与后台异常兜底。
- 放宽 `VOICE_ID_PATTERN` 以兼容含空格/斜杠/中文的音色 ID；加固 base64 音频校验与英文 CoT 裸输出拦截。
- 修复 WebUI 切换会话时被轮询丢弃/回弹、SVG 折线图拉伸、非本月徽章文案冲突与多余定时器。
- 将纯逻辑拆分至 `state.py`、`report.py`、`prompts.py`；状态与报告改用合并异步原子写盘并限制最大保留会话数。
- 补充 `LICENSE`、`.gitignore`、`config.example.toml`、`CHANGELOG.md` 与标准库 `unittest` 测试套件（`tests/test_english_practice.py`），移除残留的 `webui/THIRD_PARTY_NOTICES.txt`。
