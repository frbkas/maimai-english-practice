"""英语陪练插件的语音后端适配层。

把「朗读一段英文」和具体语音来源解耦：
- 语音插件公开 API（`<插件ID>.speak` 这类「插件自己发送」接口，或返回音频的 TTS 接口）；
- MaiBot 内置语音合成（由宿主 reply 工具自带的 attach_voice 承担，在 plugin.py 的回复链路里处理）。

本模块只放纯函数与中立的数据结构，不直接访问插件上下文。
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

# 语音插件 API 的默认参数名映射；可用配置项 voice_api_args 覆盖（值为空表示不传该参数）。
DEFAULT_PARAM_MAP: dict[str, str] = {
    "stream_id": "stream_id",
    "text": "text",
    "voice": "voice",
    "instruct": "instruct",
    "speed": "speed",
    "language": "language_code",
    "with_text": "with_text",
    "scope": "scope",
}

# 兼容部分私有部署的语音插件，对其他用户无影响。
# 已知语音插件在回复链路里自带的 ReplyExtension；没有对应扩展的插件只能走 english_say 或内置语音。
REPLY_EXTENSION_BY_PLUGIN: dict[str, str] = {"dafeiyu.tts": "dafeiyu.tts.voice"}

# 兼容部分私有部署的语音插件，对其他用户无影响。
_KNOWN_SPEED_PLUGINS = ("dafeiyu.tts",)

_ADAPTER_PLUGIN_RE = re.compile(
    r"(adapter|napcat|onebot|qq_official|telegram|weixin|discord|snowluma)", re.IGNORECASE
)
_VOICE_HINT_RE = re.compile(
    r"(tts|text[_-]?to[_-]?speech|speech|synthesi[sz]e|speak|voice|语音|朗读|配音|合成)", re.IGNORECASE
)
_CATALOG_NAME_RE = re.compile(
    r"(?:^|[._-])(voices|voice_list|list_voices|voices_list|voice_catalog)$", re.IGNORECASE
)
_CATALOG_DESC_RE = re.compile(r"(音色列表|音色清单|voice list|list of voices)", re.IGNORECASE)
_SPEAK_LIKE_RE = re.compile(
    r"(speak|(?:^|[._-])say(?:[._-]|$)|tts_simple|tts_advanced|synthesi[sz]e(?:_voice)?|generate_voice|tts_generate)",
    re.IGNORECASE,
)
_UTILITY_NAME_RE = re.compile(
    r"(status|catalog|describe|validate|analy[sz]e|get_audio|send_audio|audio_list|job|submit|cancel|"
    r"config|setting|enable|disable|refresh|reload|check|test|help|list_|get_|set_|delete_|mark_|clear_|"
    r"fetch_|query_|search_|reader_|panel|report|history|start|stop|pause|resume|screenshot|pick_file)",
    re.IGNORECASE,
)
_SYNTH_NAME_RE = re.compile(
    r"(synth|synthesi[sz]e|tts_simple|tts_advanced|generate|tts_generate)", re.IGNORECASE
)

_AUDIO_KEYS = ("audio_base64", "audio_b64", "voice_base64", "data_base64", "audio", "base64")
_AUDIO_REF_KEYS = ("audio_id", "file_id", "audio_key")


def _text(value: Any) -> str:
    return str(value or "").strip()


def api_full_name(entry: Mapping[str, Any]) -> str:
    """读出 API 的完整调用名（plugin_id.name）。"""
    full_name = _text(entry.get("full_name"))
    if full_name:
        return full_name
    plugin_id = _text(entry.get("plugin_id"))
    name = _text(entry.get("name"))
    if plugin_id and name:
        return f"{plugin_id}.{name}"
    return name


def _entry_name(entry: Mapping[str, Any]) -> str:
    name = _text(entry.get("name"))
    if name:
        return name
    full_name = api_full_name(entry)
    return full_name.rsplit(".", 1)[-1] if full_name else ""


def _metadata(entry: Mapping[str, Any]) -> dict[str, Any]:
    raw = entry.get("metadata")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _is_voice_catalog(name: str, desc: str) -> bool:
    return bool(_CATALOG_NAME_RE.search(name) or _CATALOG_DESC_RE.search(desc))


def normalize_result_payload(result: Any) -> tuple[bool | None, dict[str, Any], str]:
    """兼容 {success: ...} 与 {ok: ..., data: {...}} 两种返回外壳。

    返回 (成功标志或 None, 合并后的数据, 错误文案)。
    """
    if not isinstance(result, Mapping):
        return None, {}, ""
    ok: bool | None = None
    if "success" in result:
        ok = result.get("success") is True
    elif "ok" in result:
        ok = result.get("ok") is True
    error = ""
    raw_error = result.get("error")
    if isinstance(raw_error, Mapping):
        error = _text(raw_error.get("message")) or _text(raw_error.get("code"))
    elif raw_error not in (None, "", False):
        error = str(raw_error)
    payload: dict[str, Any] = dict(result)
    for key in ("data", "result"):
        nested = result.get(key)
        if isinstance(nested, Mapping):
            payload = {**result, **nested}
            break
    return ok, payload, error


def _score_candidate(full_name: str, name: str, desc: str, plugin_id: str, meta: Mapping[str, Any]) -> tuple[int, bool]:
    """返回 (排序分, 是否可以自动选用)。"""
    score = 0
    strong = False
    speech_kind = _text(meta.get("speech_kind")).lower()
    if speech_kind in ("send", "synth"):
        strong = True
        score += 80
    lowered = full_name.lower()
    if name.lower() in ("speak", "tts_simple"):
        score += 100
        strong = True
    if _SPEAK_LIKE_RE.search(name):
        score += 60
        strong = True
    if "tts" in lowered or "voice" in lowered or "speech" in lowered:
        score += 40
    if "语音合成" in desc or "朗读" in desc or "text to speech" in desc.lower():
        score += 20
        strong = True
    if "语音" in desc or "voice" in desc.lower():
        score += 10
    if "发送" in desc and "语音" in desc:
        score += 15
        strong = True
    if plugin_id in _KNOWN_SPEED_PLUGINS:
        score += 30
        strong = True
    return score, strong


def discover_voice_apis(api_entries: list[Any] | None, own_plugin_id: str = "") -> list[dict[str, Any]]:
    """从 api.list 结果里挑出可能用来朗读语音的公开 API，按可信度排序。"""
    candidates: list[dict[str, Any]] = []
    for entry in api_entries or []:
        if not isinstance(entry, Mapping):
            continue
        plugin_id = _text(entry.get("plugin_id"))
        if own_plugin_id and plugin_id == own_plugin_id:
            continue
        if _ADAPTER_PLUGIN_RE.search(plugin_id) or _ADAPTER_PLUGIN_RE.search(_text(entry.get("full_name"))):
            continue
        full_name = api_full_name(entry)
        if not full_name:
            continue
        name = _entry_name(entry)
        desc = _text(entry.get("description"))
        if _is_voice_catalog(name, desc) or _UTILITY_NAME_RE.search(name):
            continue
        if not _VOICE_HINT_RE.search(f"{full_name} {desc}"):
            continue
        meta = _metadata(entry)
        score, strong = _score_candidate(full_name, name, desc, plugin_id, meta)
        if score <= 0:
            continue
        candidates.append(
            {
                "full_name": full_name,
                "name": name,
                "plugin_id": plugin_id,
                "description": desc,
                "metadata": meta,
                "score": score,
                "strong": strong,
            }
        )
    candidates.sort(key=lambda item: (-int(item["score"]), str(item["full_name"]).casefold()))
    return candidates


@dataclass
class VoiceApiSpec:
    """一次英语朗读要调用的语音 API 及参数约定。"""

    api_name: str
    plugin_id: str = ""
    kind: str = "send"  # send: 插件自己发送；synth: 返回音频、由本插件发送
    supports_speed: bool = False
    supports_instruct: bool = True
    supports_voice: bool = True
    supports_language: bool = False
    supports_with_text: bool = False
    param_map: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PARAM_MAP))
    wrap_key: str = ""
    fixed_args: dict[str, Any] = field(default_factory=dict)

    def reply_extension(self) -> str:
        return REPLY_EXTENSION_BY_PLUGIN.get(self.plugin_id, "")


def _profile_for(plugin_id: str, full_name: str) -> str:
    hint = f"{plugin_id} {full_name}".lower()
    if "maimai-tts" in hint:
        return "maimai_tts"
    return ""


def _resolve_kind(requested: str, meta: Mapping[str, Any], name: str, desc: str) -> str:
    requested = (requested or "auto").lower()
    if requested in ("send", "synth"):
        return requested
    declared = _text(meta.get("speech_kind")).lower()
    if declared in ("send", "synth"):
        return declared
    if _SYNTH_NAME_RE.search(name) or "audio_base64" in desc:
        return "synth"
    return "send"


def _resolve_supports(meta: Mapping[str, Any], plugin_id: str) -> set[str]:
    declared = meta.get("supports")
    if isinstance(declared, (list, tuple, set)):
        values = {_text(item).lower() for item in declared if _text(item)}
        if values:
            return values
    if plugin_id in _KNOWN_SPEED_PLUGINS:
        return {"text", "voice", "instruct", "with_text", "speed"}
    return {"text", "voice", "instruct"}


def build_voice_api_spec(
    entry: Mapping[str, Any], *, kind: str = "auto", param_map: Mapping[str, str] | None = None
) -> VoiceApiSpec:
    """根据 API 条目构造调用约定；内置已知插件的适配档案，其余走通用语义。"""
    full_name = api_full_name(entry)
    plugin_id = _text(entry.get("plugin_id")) or (full_name.rsplit(".", 1)[0] if "." in full_name else "")
    name = _entry_name(entry)
    desc = _text(entry.get("description"))
    meta = _metadata(entry)
    override = dict(param_map or {})
    profile = _profile_for(plugin_id, full_name)

    if profile == "maimai_tts":
        # 麦麦多平台TTS语音（WhiteCloudOL.maimai-tts-plugin）：tts_simple / tts_advanced 都可用 output=audio 拿音频引用，再按块读取。
        simple_map = {"instruct": "style_hint", "voice": "voice_id", "with_text": "keep_text"}
        requested = (kind or "auto").lower()
        if requested == "send":
            merged = {**DEFAULT_PARAM_MAP, **simple_map, "scope": "", **override}
            return VoiceApiSpec(
                api_name=full_name,
                plugin_id=plugin_id,
                kind="send",
                supports_speed=False,
                supports_instruct=True,
                supports_voice=True,
                supports_with_text=True,
                param_map=merged,
                fixed_args={"output": "send"},
            )
        if "advanced" in name.lower():
            merged = {"voice": "voice_id", "instruct": "style_hint", "speed": "speed", **override}
            return VoiceApiSpec(
                api_name=full_name,
                plugin_id=plugin_id,
                kind="synth",
                supports_speed=True,
                supports_instruct=True,
                supports_voice=True,
                supports_with_text=False,
                param_map=merged,
                wrap_key="request",
                fixed_args={"output": "audio"},
            )
        merged = {"instruct": "style_hint", "voice": "voice_id", **override}
        return VoiceApiSpec(
            api_name=full_name,
            plugin_id=plugin_id,
            kind="synth",
            supports_speed=False,
            supports_instruct=True,
            supports_voice=True,
            supports_with_text=False,
            param_map=merged,
            fixed_args={"output": "audio"},
        )

    merged = {**DEFAULT_PARAM_MAP, **override}
    supports = _resolve_supports(meta, plugin_id)
    return VoiceApiSpec(
        api_name=full_name,
        plugin_id=plugin_id,
        kind=_resolve_kind(kind, meta, name, desc),
        supports_speed="speed" in supports,
        supports_instruct="instruct" in supports,
        supports_voice="voice" in supports,
        supports_language="language" in supports,
        supports_with_text="with_text" in supports,
        param_map=merged,
    )


def parse_param_map(text: str | None) -> dict[str, str]:
    """解析 voice_api_args：`instruct=style_hint, voice=voice_id, with_text=`（空值表示不传）。"""
    mapping: dict[str, str] = {}
    raw = str(text or "").strip()
    if not raw:
        return mapping
    for piece in re.split(r"[,;\n，；]+", raw):
        if "=" not in piece:
            continue
        key, _, value = piece.partition("=")
        key = key.strip().lower()
        if key not in DEFAULT_PARAM_MAP:
            continue
        mapping[key] = value.strip()
    return mapping


def build_api_args(
    spec: VoiceApiSpec,
    *,
    stream_id: str,
    text: str,
    with_text: bool,
    instruct: str,
    voice: str,
    speed: float | None,
    language: str = "",
    scope: str = "c2c",
) -> dict[str, Any]:
    """按调用约定组装 api.call 的 args。"""
    speed_value = float(speed) if isinstance(speed, (int, float)) else 1.0
    wants_speed = bool(spec.supports_speed and abs(speed_value - 1.0) > 1e-6)

    if spec.wrap_key:
        inner: dict[str, Any] = {**spec.fixed_args}
        text_key = spec.param_map.get("text", "text")
        if text_key:
            inner[text_key] = text
        if spec.supports_voice and voice:
            voice_key = spec.param_map.get("voice", "voice_id")
            if voice_key:
                inner[voice_key] = voice
        if spec.supports_instruct and instruct:
            instruct_key = spec.param_map.get("instruct", "style_hint")
            if instruct_key:
                inner["control"] = {"mode": "auto", instruct_key: instruct}
        if wants_speed:
            speed_key = spec.param_map.get("speed", "speed")
            if speed_key:
                inner["parameters"] = {speed_key: speed_value}
        return {spec.wrap_key: inner}

    values: dict[str, Any] = {"text": text}
    if spec.kind == "send":
        values["stream_id"] = stream_id
        values["scope"] = scope
        if spec.supports_with_text:
            values["with_text"] = bool(with_text)
    if spec.supports_instruct and instruct:
        values["instruct"] = instruct
    if spec.supports_voice and voice:
        values["voice"] = voice
    if spec.supports_language and language:
        values["language"] = language
    if wants_speed:
        values["speed"] = speed_value

    args: dict[str, Any] = {}
    for key, value in values.items():
        actual = spec.param_map.get(key, key)
        if not actual:
            continue
        args[actual] = value
    args.update({k: v for k, v in spec.fixed_args.items() if k not in args})
    return args


def find_voice_catalog_api(api_entries: list[Any] | None, speak_api_name: str = "") -> str:
    """找到与朗读接口同插件、能列出音色的 API（优先 <前缀>.voices）。"""
    entries = [entry for entry in (api_entries or []) if isinstance(entry, Mapping)]
    if not entries:
        return ""
    speak_prefix = speak_api_name.rsplit(".", 1)[0] if "." in speak_api_name else ""
    speak_plugin = ""
    for entry in entries:
        if api_full_name(entry) == speak_api_name:
            speak_plugin = _text(entry.get("plugin_id"))
            break
    if speak_prefix:
        preferred = f"{speak_prefix}.voices"
        for entry in entries:
            full_name = api_full_name(entry)
            if full_name == preferred:
                return full_name
    if speak_plugin:
        for entry in entries:
            if _text(entry.get("plugin_id")) != speak_plugin:
                continue
            name = _entry_name(entry)
            desc = _text(entry.get("description"))
            if name.lower() in ("voices", "voice_list", "list_voices", "tts_voices") or _is_voice_catalog(name, desc):
                return api_full_name(entry)
    for entry in entries:
        name = _entry_name(entry)
        desc = _text(entry.get("description"))
        if _is_voice_catalog(name, desc):
            return api_full_name(entry)
    return ""


def find_audio_fetch_api(api_entries: list[Any] | None, speak_api_name: str) -> str:
    """找到读取音频引用的接口（如 tts_get_audio）。"""
    entries = [entry for entry in (api_entries or []) if isinstance(entry, Mapping)]
    speak_plugin = ""
    for entry in entries:
        if api_full_name(entry) == speak_api_name:
            speak_plugin = _text(entry.get("plugin_id"))
            break
    patterns = re.compile(r"(get_audio|audio_get|fetch_audio|read_audio|tts_get_audio)", re.IGNORECASE)
    ordered = [entry for entry in entries if speak_plugin and _text(entry.get("plugin_id")) == speak_plugin]
    ordered += [entry for entry in entries if entry not in ordered]
    for entry in ordered:
        name = _entry_name(entry)
        if patterns.search(name):
            return api_full_name(entry)
    return ""


def extract_voice_catalog(result: Any) -> list[dict[str, str]]:
    """从音色接口返回里整理出 [{voice_id, label, language_code}]。"""
    ok, payload, _ = normalize_result_payload(result)
    if ok is False:
        return []
    voices = payload.get("voices")
    if not isinstance(voices, list):
        return []
    catalog: list[dict[str, str]] = []
    for item in voices:
        if not isinstance(item, Mapping):
            continue
        voice_id = _text(item.get("voice_id")) or _text(item.get("id"))
        if not voice_id:
            continue
        label = _text(item.get("label")) or _text(item.get("name")) or voice_id
        language = (_text(item.get("language_code")) or _text(item.get("language"))).lower()
        catalog.append({"voice_id": voice_id, "label": label[:60], "language_code": language})
    return catalog


_DATA_URL_BASE64_RE = re.compile(r"^data:[^;,]+;base64,", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def extract_audio_base64(result: Any) -> str:
    """从语音接口返回里取出内联的 base64 音频数据。"""
    ok, payload, _ = normalize_result_payload(result)
    if ok is False:
        return ""
    for container in (payload, result, payload.get("audio"), payload.get("voice")):
        if not isinstance(container, Mapping):
            continue
        for key in _AUDIO_KEYS:
            value = container.get(key)
            if not isinstance(value, str):
                continue
            cleaned = _DATA_URL_BASE64_RE.sub("", value.strip())
            cleaned = _WHITESPACE_RE.sub("", cleaned)
            if len(cleaned) < 64:
                continue
            try:
                base64.b64decode(cleaned, validate=True)
            except (binascii.Error, ValueError):
                continue
            return cleaned
    return ""


def extract_audio_reference(result: Any) -> str:
    """从语音接口返回里取出音频引用编号（需要再调用 get_audio 类接口分块读取）。"""
    ok, payload, _ = normalize_result_payload(result)
    if ok is False:
        return ""
    audio = payload.get("audio")
    if isinstance(audio, Mapping):
        reference = _text(audio.get("audio_id")) or _text(audio.get("id"))
        if reference:
            return reference
    for key in _AUDIO_REF_KEYS:
        reference = _text(payload.get(key))
        if reference:
            return reference
    return ""


def extract_audio_chunk(result: Any) -> tuple[str, bool, int, str]:
    """解析分块读取音频接口的返回：(base64 数据, 是否结束, 下一偏移, 错误)。"""
    ok, payload, error = normalize_result_payload(result)
    if ok is False:
        return "", True, 0, error or "读取音频失败"
    raw = ""
    for key in ("data_base64", "audio_base64", "chunk_base64", "base64"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            raw = value
            break
    eof = payload.get("eof") is True or payload.get("done") is True
    next_offset = payload.get("next_offset")
    if not isinstance(next_offset, int):
        next_offset = 0
    return raw, eof, next_offset, ""