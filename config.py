"""和麦麦一起学英语插件配置。"""

import re
from typing import Any, Literal, Mapping

from maibot_sdk import Field, PluginConfigBase
from pydantic import field_validator

CONFIG_VERSION = "1.3.0"
FOLLOW_VOICE = "follow"
VOICE_ID_PATTERN = re.compile(r"[^\x00-\x1f\x7f]{1,200}")

VoiceBackend = Literal["auto", "off", "builtin", "plugin"]
VoiceApiKind = Literal["auto", "send", "synth"]

_BACKEND_ZH = {
    "choice:auto": "自动选择",
    "choice:off": "关闭（只发文字）",
    "choice:builtin": "MaiBot 内置语音合成",
    "choice:plugin": "语音插件 API",
}
_KIND_ZH = {
    "choice:auto": "自动判断",
    "choice:send": "插件自己发送语音",
    "choice:synth": "插件返回音频，由本插件发送",
}
_BACKEND_I18N = {"zh-CN": _BACKEND_ZH, "zh": _BACKEND_ZH}
_KIND_I18N = {"zh-CN": _KIND_ZH, "zh": _KIND_ZH}


class EnglishPracticeSection(PluginConfigBase):
    __ui_label__ = "英语陪练"

    config_version: str = Field(default=CONFIG_VERSION, json_schema_extra={"hidden": True})

    # ── 基础体验 ──
    enabled: bool = Field(
        default=True,
        description="开启：在聊天里说“陪我练英语”即可进入陪练模式。关闭：完全停用本插件，不响应英语陪练。",
        json_schema_extra={"label": "启用插件", "group": "基础体验"},
    )
    correct_first: bool = Field(
        default=True,
        description="开启（推荐）：你发的英文有语法、拼写或用词错误时，先单独发一条正确写法，再正常用英文回复（有语音时会合并朗读）。关闭：只正常陪聊，不主动纠错。",
        json_schema_extra={"label": "先纠错再回复", "group": "基础体验"},
    )

    # ── 语音设置 ──
    voice_backend: VoiceBackend = Field(
        default="auto",
        description="自动选择（推荐）：优先用已安装的语音插件，其次用 MaiBot 内置语音合成，都没有就只发文字。关闭：纯文字陪练。内置语音合成：强制用 MaiBot 模型设置里的语音合成。语音插件 API：强制用第三方语音插件。",
        json_schema_extra={"label": "语音回复方式", "x-widget": "select", "i18n": _BACKEND_I18N, "group": "语音设置"},
    )
    voice: str = Field(
        default=FOLLOW_VOICE,
        description="只在英语模式下生效，不影响平时中文聊天。选「跟随语音插件设置」则沿用插件默认音色；下拉列表已把英文音色排在最前，支持跨语言合成的音色也可直接用于英文，也可手动填写音色 ID。",
        json_schema_extra={"label": "英语专用音色", "group": "语音设置"},
    )
    speed: float = Field(
        default=1.0,
        ge=0.5,
        le=2.0,
        description="1.0 为正常语速，初学者建议调到 0.8–0.9 更容易听清。仅对支持语速调节的语音插件生效。",
        json_schema_extra={"label": "英语语速（0.5–2.0）", "step": 0.05, "group": "语音设置"},
    )
    voice_with_text: bool = Field(
        default=True,
        description="开启：先发英文文字再发语音，方便对照阅读。关闭：只发语音练盲听（有纠错时仍会发纠错文字，方便看清改了哪里）。注：使用 MaiBot 内置语音合成时可直接盲听；使用语音插件时需同时开启「英文直发模式」才会隐藏正文文字。",
        json_schema_extra={"label": "发语音时附带文字", "group": "语音设置"},
    )

    # ── 高级适配 ──
    skip_replyer: bool = Field(
        default=False,
        description="关闭（默认，推荐）：走 MaiBot 标准回复链路，完整兼容表情包、引用回复、人设润色及各类扩展插件。开启（进阶提速）：跳过普通回复润色直接发英文，回复更快、英语更地道，并支持语音插件纯语音盲听；但英语模式下会绕过依赖回复链路的插件。使用 MaiBot 内置语音合成时会自动走标准回复方式。",
        json_schema_extra={"label": "英文直发模式（进阶）", "group": "高级适配"},
    )
    voice_api: str = Field(
        default="",
        description="一般留空自动识别即可。只有同时装了多个语音插件、想固定用其中一个时，才需要在这里指定接口全名（格式：插件ID.接口名，例如 WhiteCloudOL.maimai-tts-plugin.tts_simple）。",
        json_schema_extra={"label": "指定语音插件接口", "placeholder": "留空自动选择", "group": "高级适配"},
    )
    voice_api_kind: VoiceApiKind = Field(
        default="auto",
        description="一般保持「自动判断」即可，常见语音插件已内置适配。仅在接入冷门语音插件失败时在 config.toml 中手动切换 send / synth。",
        json_schema_extra={"label": "语音接口调用方式", "x-widget": "select", "i18n": _KIND_I18N, "hidden": True},
    )
    voice_api_args: str = Field(
        default="",
        description="一般留空即可。仅在接入冷门语音插件且参数名不同时在 config.toml 中填写覆盖映射（如 instruct=style_hint, voice=voice_id, language=lang）。",
        json_schema_extra={"label": "语音接口参数映射", "placeholder": "一般留空", "hidden": True},
    )

    @field_validator("voice")
    @classmethod
    def validate_voice(cls, value: str) -> str:
        value = value.strip()
        if value == "":
            return FOLLOW_VOICE
        if not VOICE_ID_PATTERN.fullmatch(value):
            raise ValueError("音色须为跟随设置，或语音插件支持的音色标识。")
        return value


class EnglishPracticeConfig(PluginConfigBase):
    plugin: EnglishPracticeSection = Field(default_factory=EnglishPracticeSection)


def migrate_config(config: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """把 1.1.0 / 1.2.0 的旧配置迁移为语音后端配置（旧的 voice_reply 转成 voice_backend）。"""
    if not config:
        return config
    plugin = config.get("plugin")
    if not isinstance(plugin, Mapping):
        return config
    version = str(plugin.get("config_version") or "").strip()
    if version == CONFIG_VERSION and "voice_reply" not in plugin:
        return config
    settings = dict(plugin)
    legacy_voice_reply = settings.pop("voice_reply", None)
    if legacy_voice_reply is not None and "voice_backend" not in settings:
        settings["voice_backend"] = "auto" if bool(legacy_voice_reply) else "off"
    settings.setdefault("voice_backend", "auto")
    settings.setdefault("voice_api", "")
    settings.setdefault("voice_api_kind", "auto")
    settings.setdefault("voice_api_args", "")
    settings.setdefault("speed", 1.0)
    settings["config_version"] = CONFIG_VERSION
    return {**config, "plugin": settings}