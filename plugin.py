"""和麦麦一起学英语：英语陪练模式插件。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import json
import logging
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping

from maibot_sdk import API, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, HookOrder

from .config import FOLLOW_VOICE, VOICE_ID_PATTERN, EnglishPracticeConfig, migrate_config
from .prompts import (
    PROACTIVE_TASK_TAG,
    SAY_TOOL,
    START_TOOL,
    STOP_TOOL,
    assistant_text_from_output_items,
    build_difficulty_prompt_block,
    build_english_mode_prompt,
    build_reply_voice_hint,
    build_replyer_english_prompt,
    convert_plain_output_to_say_call as _convert_plain_output_to_say_call,
    is_proactive_turn,
    looks_like_deliverable_english as _looks_like_deliverable_english,
    neutralize_reply_conflicts_in_items as _neutralize_reply_conflicts_in_items,
    neutralize_reply_instructions as _neutralize_reply_instructions,
    patch_reply_call_voice_args,
    patch_reply_tool as _patch_reply_tool,
    patch_say_tool as _patch_say_tool,
    prune_dead_assistant_history,
    prune_reply_search_history,
    prune_tool_history,
    reply_has_attach_voice,
    tool_name as _tool_name,
)
from .report import (
    CJK_RE,
    REPORT_AUTO_COOLDOWN_SEC,
    REPORT_FILE_NAME,
    REPORT_MAX_MESSAGES,
    REPORT_MIN_MESSAGES,
    REPORT_MIN_WORDS,
    REPORT_PROMPT_TTL_SEC,
    REPORT_SCORE_LINE_RE as _REPORT_SCORE_LINE_RE,
    REPORT_WINDOWS,
    REPORT_WINDOW_SEC,
    build_report_prompt,
    build_stream_label,
    collect_english_messages,
    extract_plain_text,
    is_english_practice_message,
    message_timestamp,
    normalize_report_entry,
    parse_report_output,
    short_stream_label,
)
from .state import (
    DEFAULT_DIFFICULTY,
    DIFFICULTY_EARLY_STEP,
    DIFFICULTY_EARLY_TURNS,
    DIFFICULTY_STEP,
    GROWTH_WINDOW_SEC,
    LEVEL_HISTORY_LIMIT,
    MAX_DIFFICULTY,
    MAX_TRACKED_STREAMS,
    MIN_DIFFICULTY,
    PRACTICE_DAY_LIMIT,
    STATE_FILE_NAME,
    atomic_write_json,
    backup_corrupt_file,
    clamp_difficulty,
    compute_practice_stats,
    difficulty_step,
    iso_to_ts,
    local_date_from_iso,
    normalize_history_record,
    normalize_level_entry,
    parse_requested_difficulty,
    prune_stream_maps,
    today_local_date,
)
from .voice_backend import (
    VoiceApiSpec,
    all_known_voice_reply_extensions,
    build_api_args,
    build_voice_api_spec,
    discover_voice_apis,
    extract_audio_base64,
    extract_audio_chunk,
    extract_audio_reference,
    extract_voice_catalog,
    find_audio_fetch_api,
    find_voice_catalog_api,
    lookup_api_version,
    normalize_result_payload,
    parse_param_map,
    strip_audio_tags,
)

LOGGER = logging.getLogger(__name__)
PROACTIVE_REPLY_TTL_SEC = 180
VOICE_REFRESH_SEC = 600
VOICE_RETRY_BASE_SEC = 3
VOICE_RETRY_MAX_SEC = 60
VOICE_INITIAL_REFRESH_SEC = 2.0
AUDIO_FETCH_CHUNK_LIMIT = 245760
AUDIO_FETCH_MAX_BYTES = 32 * 1024 * 1024
AUDIO_FETCH_MAX_ROUNDS = 512
LEGACY_PLUGIN_IDS = ("english.practice",)
STREAM_LABEL_REFRESH_SEC = 60
_LANG_CODE_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,32}")


class EnglishPracticePlugin(MaiBotPlugin):
    config_model = EnglishPracticeConfig

    def __init__(self) -> None:
        super().__init__()
        self._active: dict[str, str] = {}
        self._state_loaded = False
        self._session_levels: dict[str, dict[str, Any]] = {}
        self._practice_days: dict[str, list[str]] = {}
        self._level_history: dict[str, list[dict[str, Any]]] = {}
        self._stream_labels: dict[str, str] = {}
        self._stream_labels_checked_at = 0.0
        self._legacy_checked = False
        self._last_stream_id = ""
        self._voice_choices: list[dict[str, str]] = []
        self._voice_error = ""
        self._api_catalog: list[dict[str, Any]] = []
        self._api_error = ""
        self._builtin_tts_hint: bool | None = None
        self._voice_refresh_wakeup = asyncio.Event()
        self._voice_task: asyncio.Task[None] | None = None
        self._report: dict[str, Any] = {}
        self._reports: dict[str, dict[str, Any]] = {}
        self._report_loaded = False
        self._report_errors: dict[str, str] = {}
        self._report_notices: dict[str, str] = {}
        self._report_busy_streams: set[str] = set()
        self._report_last_attempt: dict[str, float] = {}
        self._report_tasks: dict[str, asyncio.Task[None]] = {}
        self._report_lock = asyncio.Lock()
        self._proactive_streams: dict[str, float] = {}
        self._direct_say_pending: dict[str, float] = {}
        self._pending_reply_voice: dict[str, dict[str, Any]] = {}
        self._reply_voice_tasks: set[asyncio.Task[None]] = set()
        self._pending_state_payload: dict[str, Any] | None = None
        self._state_write_task: asyncio.Task[None] | None = None
        self._pending_report_payload: dict[str, Any] | None = None
        self._report_write_task: asyncio.Task[None] | None = None

    async def on_load(self) -> None:
        self._ensure_state_loaded()
        self._ensure_report_loaded()
        # 语音 API 由后台任务在同批插件加载完成后探测，避免启动时对端插件尚未就绪。
        self._voice_task = asyncio.create_task(self._refresh_voice_choices())
        LOGGER.info("学英语插件已加载，当前英语模式会话数: %d", len(self._active))

    async def on_unload(self) -> None:
        await self._cancel_task(self._voice_task)
        self._voice_task = None
        report_tasks = list(self._report_tasks.values())
        self._report_tasks.clear()
        self._report_busy_streams.clear()
        for task in report_tasks:
            await self._cancel_task(task)
        pending_tasks = list(self._reply_voice_tasks)
        self._reply_voice_tasks.clear()
        self._pending_reply_voice.clear()
        for task in pending_tasks:
            await self._cancel_task(task)
        # 等待尚未完成的合并异步写盘落盘，避免卸载时丢状态。
        for write_task in (self._state_write_task, self._report_write_task):
            if write_task is not None and not write_task.done():
                try:
                    await write_task
                except Exception:
                    LOGGER.exception("学英语插件卸载等待写盘失败")
        self._state_write_task = None
        self._report_write_task = None
        LOGGER.info("学英语插件已卸载")

    @staticmethod
    async def _cancel_task(task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            LOGGER.exception("学英语插件后台任务停止时出错")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        if scope == "self":
            LOGGER.info("学英语插件配置已更新")
            self._voice_refresh_wakeup.set()

    def normalize_plugin_config(self, config_data: Mapping[str, Any] | None) -> tuple[dict[str, Any], bool]:
        migrated = migrate_config(config_data)
        normalized, changed = super().normalize_plugin_config(migrated)
        return normalized, bool(changed or migrated is not config_data)

    def _config_instance(self) -> Any:
        cfg = getattr(self, "_plugin_config_instance", None)
        if cfg is not None:
            return cfg
        try:
            return self.config
        except RuntimeError:
            return None

    def _plugin_setting(self, name: str, default: Any = None) -> Any:
        cfg = self._config_instance()
        plugin = getattr(cfg, "plugin", None) if cfg is not None else None
        return getattr(plugin, name, default) if plugin is not None else default

    def _own_plugin_id(self) -> str:
        try:
            return str(getattr(self.ctx, "plugin_id", "") or "")
        except RuntimeError:
            return ""

    def _voice_backend_mode(self) -> str:
        mode = str(self._plugin_setting("voice_backend", "auto") or "auto").strip().lower()
        return mode if mode in ("auto", "off", "builtin", "plugin") else "auto"

    def _resolve_plugin_spec(self) -> VoiceApiSpec | None:
        """按配置或自动探测得到语音插件 API 的调用约定；关闭/内置模式返回 None。"""
        mode = self._voice_backend_mode()
        if mode in ("off", "builtin"):
            return None
        kind = str(self._plugin_setting("voice_api_kind", "auto") or "auto").strip().lower()
        param_map = parse_param_map(self._plugin_setting("voice_api_args", ""))
        configured = str(self._plugin_setting("voice_api", "") or "").strip()
        if configured:
            entry: dict[str, Any] | None = None
            for item in self._api_catalog:
                if configured in (str(item.get("full_name") or ""), str(item.get("name") or "")):
                    entry = item
                    break
            if entry is None:
                entry = {
                    "full_name": configured,
                    "name": configured.rsplit(".", 1)[-1],
                    "plugin_id": configured.rsplit(".", 1)[0] if "." in configured else "",
                    "description": "",
                }
            return build_voice_api_spec(entry, kind=kind, param_map=param_map)
        candidates = [
            item
            for item in discover_voice_apis(self._api_catalog, own_plugin_id=self._own_plugin_id())
            if item.get("strong")
        ]
        if candidates:
            return build_voice_api_spec(candidates[0], kind=kind, param_map=param_map)
        return None

    def _effective_voice_backend(self, reply_has_voice: bool | None = None, spec: VoiceApiSpec | None = None) -> str:
        """解析本轮实际使用的语音后端：off / builtin / plugin。"""
        mode = self._voice_backend_mode()
        if mode == "off":
            return "off"
        if mode == "builtin":
            available = self._builtin_tts_hint if reply_has_voice is None else reply_has_voice
            return "builtin" if (available is None or available) else "off"
        if mode == "plugin":
            active_spec = spec if spec is not None else self._resolve_plugin_spec()
            return "plugin" if active_spec is not None else "off"
        if (spec if spec is not None else self._resolve_plugin_spec()) is not None:
            return "plugin"
        builtin_available = self._builtin_tts_hint if reply_has_voice is None else reply_has_voice
        return "builtin" if builtin_available is True else "off"

    async def _refresh_voice_choices_once(self) -> bool:
        try:
            apis = await self.ctx.call_capability("api.list", timeout_ms=5000)
        except Exception as exc:
            self._api_error = "暂未读取到插件 API 列表，请稍后重新打开设置。"
            LOGGER.debug("读取插件 API 列表失败：%s", exc)
            return False
        if not isinstance(apis, list):
            self._api_error = "暂未读取到插件 API 列表，请稍后重新打开设置。"
            return False
        self._api_catalog = [dict(item) for item in apis if isinstance(item, Mapping)]
        self._api_error = ""
        spec = self._resolve_plugin_spec()
        catalog_api = find_voice_catalog_api(self._api_catalog, spec.api_name if spec is not None else "")
        if not catalog_api:
            self._voice_choices = []
            self._voice_error = "" if spec is None else "所选语音插件未提供音色列表，可手动填写音色 ID。"
            return True
        catalog_version = lookup_api_version(self._api_catalog, catalog_api)
        try:
            result = await self.ctx.call_capability(
                "api.call",
                timeout_ms=10000,
                api_name=catalog_api,
                version=catalog_version,
                args={},
            )
        except Exception as exc:
            self._voice_error = "暂未读取到语音插件音色列表，请稍后重新打开设置。"
            LOGGER.debug("读取语音插件音色列表失败：%s", exc)
            return False
        raw_items = list(extract_voice_catalog(result))
        if "maimai-tts" in catalog_api.lower() or catalog_api.lower().endswith(".tts_voices"):
            for extra_args in ({"source": "preset"}, {"source": "account", "refresh": False}):
                try:
                    extra_result = await self.ctx.call_capability(
                        "api.call",
                        timeout_ms=10000,
                        api_name=catalog_api,
                        version=catalog_version,
                        args=extra_args,
                    )
                    raw_items.extend(extract_voice_catalog(extra_result))
                except Exception as exc:
                    LOGGER.debug("读取 %s 音色列表失败：%s", extra_args.get("source"), exc)
        catalog: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_items:
            voice_id = item["voice_id"]
            if not VOICE_ID_PATTERN.fullmatch(voice_id) or voice_id in seen:
                continue
            label = item["label"][:60] or voice_id
            language = item["language_code"]
            if language and not _LANG_CODE_PATTERN.fullmatch(language):
                language = ""
            catalog.append({"voice_id": voice_id, "label": label, "language_code": language})
            seen.add(voice_id)
        if not catalog:
            self._voice_error = "语音插件暂未返回可用音色列表，请稍后重新打开设置。"
            return False
        self._voice_choices = catalog
        self._voice_error = ""
        return True

    async def _refresh_voice_choices(self) -> None:
        try:
            await asyncio.wait_for(self._voice_refresh_wakeup.wait(), timeout=VOICE_INITIAL_REFRESH_SEC)
        except asyncio.TimeoutError:
            pass
        self._voice_refresh_wakeup.clear()
        retry_delay = VOICE_RETRY_BASE_SEC
        while True:
            try:
                ok = await self._refresh_voice_choices_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("刷新语音插件音色列表异常")
                ok = False
            if ok:
                timeout = VOICE_REFRESH_SEC
                retry_delay = VOICE_RETRY_BASE_SEC
            else:
                timeout = retry_delay
                retry_delay = min(VOICE_RETRY_MAX_SEC, retry_delay * 2)
            try:
                await asyncio.wait_for(self._voice_refresh_wakeup.wait(), timeout=timeout)
                # 配置变更主动唤醒时重置退避，尽快重新探测。
                retry_delay = VOICE_RETRY_BASE_SEC
            except asyncio.TimeoutError:
                pass
            self._voice_refresh_wakeup.clear()

    @staticmethod
    def _is_english_voice(item: Mapping[str, Any]) -> bool:
        language = str(item.get("language_code") or "").strip().lower()
        return language == "en" or language.startswith("en-") or language.startswith("en_")

    def _voice_options(self) -> dict[str, str]:
        options: dict[str, str] = {FOLLOW_VOICE: "跟随语音插件设置"}
        catalog = sorted(
            self._voice_choices,
            key=lambda item: (0 if self._is_english_voice(item) else 1, item["label"].casefold()),
        )
        used = set(options.values())
        for item in catalog:
            voice_id, label = item["voice_id"], item["label"]
            if voice_id == FOLLOW_VOICE:
                continue
            if label in used:
                label = f"{label} · {voice_id[-6:]}"
            used.add(label)
            options[voice_id] = label
        current = str(self._plugin_setting("voice", FOLLOW_VOICE) or FOLLOW_VOICE)
        if current and current not in options:
            options[current] = f"已配置 · {current}"
        return options

    def _voice_status(self, spec: VoiceApiSpec | None = None) -> tuple[str, str]:
        """返回 (设置页详细提示, 面板顶部短标签)。"""
        mode = self._voice_backend_mode()
        active_spec = spec if spec is not None else self._resolve_plugin_spec()
        backend = self._effective_voice_backend(spec=active_spec)
        if backend == "plugin" and active_spec is not None:
            extras: list[str] = []
            if self._voice_choices:
                extras.append(f"已加载 {len(self._voice_choices)} 个音色")
            extras.append("支持语速" if active_spec.supports_speed else "不支持语速")
            hint = f"当前生效：语音插件 {active_spec.api_name}（{' · '.join(extras)}）"
            short = f"语音：{active_spec.plugin_id or active_spec.api_name}"
            return hint, short
        if backend == "builtin":
            return (
                "当前生效：MaiBot 内置语音合成（音色与语速由 MaiBot 模型设置决定）",
                "语音：MaiBot 内置语音",
            )
        if mode == "off":
            return "当前生效：仅发送文字，不发送语音", "语音：已关闭"
        if mode == "builtin":
            return (
                "当前未检测到 MaiBot 内置语音合成（请检查模型设置），将自动降级为仅发文字。",
                "语音：未检测到，只发文字",
            )
        if mode == "plugin":
            return (
                "当前未命中可用语音插件，将自动降级为仅发文字；请检查语音插件是否已启用。",
                "语音：未检测到，只发文字",
            )
        if self._builtin_tts_hint is None:
            return (
                "当前生效：暂未检测到语音插件；如果已在 MaiBot 里配置内置语音合成，开始聊天后会自动启用，否则只发文字。",
                "语音：开始聊天后自动检测",
            )
        return (
            "当前生效：仅发送文字（未检测到语音插件或 MaiBot 内置语音合成）",
            "语音：未检测到，只发文字",
        )

    def get_webui_config_schema(self, **kwargs: Any) -> dict[str, Any]:
        schema = super().get_webui_config_schema(**kwargs)
        fields = schema.get("sections", {}).get("plugin", {}).get("fields", {})
        if not isinstance(fields, dict):
            return schema

        spec = self._resolve_plugin_spec()
        backend = self._effective_voice_backend(spec=spec)
        candidates = discover_voice_apis(self._api_catalog, own_plugin_id=self._own_plugin_id())
        current_voice_api = str(self._plugin_setting("voice_api", "") or "").strip()

        # 1. 在「语音方式」下实时展示当前命中的语音后端状态
        backend_field = fields.get("voice_backend")
        if isinstance(backend_field, dict):
            backend_field["hint"], _ = self._voice_status(spec)

        # 2. 直发模式在内置语音下的生效说明
        skip_field = fields.get("skip_replyer")
        if isinstance(skip_field, dict) and backend == "builtin":
            skip_field["hint"] = "当前使用内置语音合成，已自动改用普通回复方式，确保语音正常附带。"

        # 2.5 关闭英文直发模式时插件语音无法盲听
        with_text_field = fields.get("voice_with_text")
        if isinstance(with_text_field, dict) and backend == "plugin" and not self._skip_replyer():
            with_text_field["hint"] = "当前已关闭英文直发模式：语音会在文字回复之后补发，所以关闭本项时文字仍会先发出。"

        # 3. 语音插件 API 动态下拉列表
        field = fields.get("voice_api")
        if isinstance(field, dict):
            if candidates:
                labels: dict[str, str] = {"": "自动选择（推荐）"}
                for item in candidates:
                    label = str(item["full_name"])
                    desc = str(item.get("description") or "").strip()
                    if desc:
                        label = f"{label} · {desc[:36]}"
                    labels[str(item["full_name"])] = label
                if current_voice_api and current_voice_api not in labels:
                    labels[current_voice_api] = f"已配置 · {current_voice_api}"
                choice_i18n = {f"choice:{key}": label for key, label in labels.items()}
                field.update(type="string", ui_type="select", choices=list(labels))
                field["i18n"] = {"zh-CN": choice_i18n, "zh": choice_i18n}
                field["hint"] = "从探测到的语音插件 API 里选择；留空按名称和说明自动挑选。"
            elif self._api_error:
                field["hint"] = self._api_error
            else:
                field["hint"] = (
                    "未探测到语音插件 API；可留空改用 MaiBot 内置语音合成，"
                    "也可以手动填写插件 API 全名（格式：插件ID.接口名，例如 WhiteCloudOL.maimai-tts-plugin.tts_simple）。"
                )

        # 4. 英语学习音色动态下拉列表
        field = fields.get("voice")
        if isinstance(field, dict):
            if self._voice_choices:
                options = self._voice_options()
                choice_i18n = {f"choice:{key}": label for key, label in options.items()}
                field.update(type="string", ui_type="select", choices=list(options))
                field["i18n"] = {"zh-CN": choice_i18n, "zh": choice_i18n}
                field["hint"] = (
                    "英文音色排在最前；列表来自所选语音插件，改完语音设置并保存后重新打开即可刷新。"
                )
            else:
                field["placeholder"] = "留空跟随插件默认音色，或填音色 ID"
                field["hint"] = self._voice_error or "所选语音插件未提供音色列表时，可直接填写音色 ID。"

        # 5. 语速倍率生效提示
        field = fields.get("speed")
        if isinstance(field, dict):
            if backend == "plugin" and spec is not None and not spec.supports_speed:
                field["hint"] = "当前语音插件接口未声明支持语速参数，这个倍率不会生效。"
            elif backend == "builtin":
                field["hint"] = "内置语音合成的语速由 MaiBot 模型设置里的语音合成模型决定，这里不生效。"
            else:
                field["hint"] = "作用于英语语音；1.0 为原速，范围 0.5–2.0，仅对支持语速参数的语音插件生效。"
        return schema

    def _state_file(self) -> Path:
        paths = getattr(self.ctx, "paths", None)
        data_dir = getattr(paths, "data_dir", None) or Path("data") / "plugins" / (
            self._own_plugin_id() or "frbkas.english-practice"
        )
        return Path(data_dir) / STATE_FILE_NAME

    def _report_file(self) -> Path:
        return self._state_file().parent / REPORT_FILE_NAME

    # 兼容静态方法别名（供既有外部/测试引用）。
    _atomic_write_json = staticmethod(atomic_write_json)
    _backup_corrupt_file = staticmethod(backup_corrupt_file)
    _clamp_difficulty = staticmethod(clamp_difficulty)
    _parse_requested_difficulty = staticmethod(parse_requested_difficulty)
    _normalize_level_entry = staticmethod(normalize_level_entry)
    _iso_to_ts = staticmethod(iso_to_ts)
    _local_date_from_iso = staticmethod(local_date_from_iso)
    _today_local_date = staticmethod(today_local_date)
    _normalize_history_record = staticmethod(normalize_history_record)
    _normalize_report_entry = staticmethod(normalize_report_entry)
    _extract_plain_text = staticmethod(extract_plain_text)
    _message_timestamp = staticmethod(message_timestamp)
    _is_english_practice_message = staticmethod(is_english_practice_message)
    _collect_english_messages = staticmethod(collect_english_messages)
    _build_report_prompt = staticmethod(build_report_prompt)
    _parse_report_output = staticmethod(parse_report_output)
    _short_stream_label = staticmethod(short_stream_label)
    _reply_has_attach_voice = staticmethod(reply_has_attach_voice)
    _prune_tool_history = staticmethod(prune_tool_history)
    _prune_reply_search_history = staticmethod(prune_reply_search_history)
    _prune_dead_assistant_history = staticmethod(prune_dead_assistant_history)
    _is_proactive_turn = staticmethod(is_proactive_turn)
    _patch_reply_call_voice_args = staticmethod(patch_reply_call_voice_args)

    def _migrate_legacy_data(self) -> None:
        """新目录无状态/报告文件时，从旧插件 ID 目录复制历史数据（不删除旧文件）。"""
        if self._legacy_checked:
            return
        self._legacy_checked = True
        try:
            target_dir = self._state_file().parent
            if (target_dir / STATE_FILE_NAME).is_file() or (target_dir / REPORT_FILE_NAME).is_file():
                return
            target_resolved = target_dir.resolve()
            for legacy_id in LEGACY_PLUGIN_IDS:
                legacy_dir = target_dir.parent / legacy_id
                if not legacy_dir.is_dir():
                    continue
                if legacy_dir.resolve() == target_resolved:
                    continue
                copied = False
                for filename in (STATE_FILE_NAME, REPORT_FILE_NAME):
                    src = legacy_dir / filename
                    if src.is_file():
                        target_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, target_dir / filename)
                        copied = True
                if copied:
                    LOGGER.info("已从旧插件目录 %s 迁移练习数据", legacy_dir)
                    return
        except Exception:
            LOGGER.exception("从旧插件目录迁移练习数据失败")

    def _prune_tracked_streams(self) -> int:
        return prune_stream_maps(
            self._active,
            self._last_stream_id,
            self._level_history,
            self._practice_days,
            self._reports,
            self._session_levels,
            self._practice_days,
            self._level_history,
            self._reports,
            self._report_last_attempt,
            self._report_errors,
            self._report_notices,
            self._stream_labels,
            max_streams=MAX_TRACKED_STREAMS,
        )

    async def _drain_json_writes(self, kind: Literal["state", "report"], path: Path) -> None:
        pending_attr = "_pending_state_payload" if kind == "state" else "_pending_report_payload"
        label = "英语模式状态文件" if kind == "state" else "英语水平分析缓存"
        while True:
            snapshot = getattr(self, pending_attr)
            if snapshot is None:
                return
            setattr(self, pending_attr, None)
            try:
                await asyncio.to_thread(atomic_write_json, path, snapshot)
            except Exception:
                LOGGER.exception("异步保存%s失败", label)

    def _schedule_json_write(self, kind: Literal["state", "report"], path: Path, payload: dict[str, Any]) -> None:
        snapshot = copy.deepcopy(payload)
        pending_attr = "_pending_state_payload" if kind == "state" else "_pending_report_payload"
        task_attr = "_state_write_task" if kind == "state" else "_report_write_task"
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            atomic_write_json(path, snapshot)
            return
        setattr(self, pending_attr, snapshot)
        task: asyncio.Task[None] | None = getattr(self, task_attr)
        if task is None or task.done():
            setattr(self, task_attr, loop.create_task(self._drain_json_writes(kind, path)))

    def _ensure_state_loaded(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        self._migrate_legacy_data()
        try:
            path = self._state_file()
            if not path.is_file():
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
            streams = raw.get("active_streams") if isinstance(raw, dict) else None
            if isinstance(streams, dict):
                self._active = {str(key): str(value) for key, value in streams.items() if str(key).strip()}
            levels = raw.get("session_levels") if isinstance(raw, dict) else None
            if isinstance(levels, dict):
                for key, value in levels.items():
                    stream_id = str(key).strip()
                    entry = normalize_level_entry(value)
                    if stream_id and entry is not None:
                        self._session_levels[stream_id] = entry
            had_practice_days = False
            raw_days = raw.get("practice_days") if isinstance(raw, dict) else None
            if isinstance(raw_days, dict):
                had_practice_days = True
                for key, value in raw_days.items():
                    stream_id = str(key).strip()
                    if not stream_id or not isinstance(value, list):
                        continue
                    days: list[str] = []
                    for item in value:
                        day = str(item or "").strip()
                        try:
                            datetime.strptime(day, "%Y-%m-%d")
                        except ValueError:
                            continue
                        if day not in days:
                            days.append(day)
                    days.sort()
                    if days:
                        self._practice_days[stream_id] = days[-PRACTICE_DAY_LIMIT:]
            had_history = False
            raw_history = raw.get("level_history") if isinstance(raw, dict) else None
            if isinstance(raw_history, dict):
                had_history = True
                for key, value in raw_history.items():
                    stream_id = str(key).strip()
                    if not stream_id or not isinstance(value, list):
                        continue
                    records: list[dict[str, Any]] = []
                    for item in value:
                        record = normalize_history_record(item)
                        if record is not None:
                            records.append(record)
                    records.sort(key=lambda item: item["ts"])
                    if records:
                        self._level_history[stream_id] = records[-LEVEL_HISTORY_LIMIT:]
            raw_labels = raw.get("stream_labels") if isinstance(raw, dict) else None
            if isinstance(raw_labels, dict):
                for key, value in raw_labels.items():
                    sid = str(key or "").strip()
                    label = str(value or "").strip()
                    if sid and label:
                        self._stream_labels[sid] = label[:40]
            last_stream = raw.get("last_stream_id") if isinstance(raw, dict) else None
            if isinstance(last_stream, str):
                self._last_stream_id = last_stream.strip()
            if not self._last_stream_id and self._active:
                # 兼容 1.2.0 旧状态：已在英语模式中但没有 last_stream_id 时，从当前会话恢复。
                self._last_stream_id = next(iter(self._active))
            if not had_practice_days:
                for stream_id, active_iso in self._active.items():
                    day = local_date_from_iso(active_iso)
                    if day:
                        days = self._practice_days.setdefault(stream_id, [])
                        if day not in days:
                            days.append(day)
                            days.sort()
            if not had_history:
                for stream_id, entry in self._session_levels.items():
                    if self._level_history.get(stream_id):
                        continue
                    baseline_ts = iso_to_ts(self._active.get(stream_id)) or time.time()
                    self._level_history[stream_id] = [
                        {"ts": round(baseline_ts, 3), "score": entry["score"], "turns": entry["turns"]}
                    ]
        except Exception:
            LOGGER.exception("读取英语模式状态文件失败，已备份损坏文件并按未激活处理")
            backup_corrupt_file(self._state_file())
            self._active = {}
            self._session_levels = {}
            self._practice_days = {}
            self._level_history = {}
            self._stream_labels = {}
            self._last_stream_id = ""

    def _save_state(self) -> None:
        try:
            self._prune_tracked_streams()
            payload = {
                "active_streams": self._active,
                "session_levels": self._session_levels,
                "practice_days": self._practice_days,
                "level_history": self._level_history,
                "stream_labels": self._stream_labels,
                "last_stream_id": self._last_stream_id,
            }
            self._schedule_json_write("state", self._state_file(), payload)
        except Exception:
            LOGGER.exception("保存英语模式状态文件失败")

    def _is_active(self, stream_id: str) -> bool:
        self._ensure_state_loaded()
        return bool(stream_id) and stream_id in self._active

    def _add_practice_day(self, stream_id: str, day: str | None = None) -> bool:
        self._ensure_state_loaded()
        day_value = (day or today_local_date()).strip()
        try:
            datetime.strptime(day_value, "%Y-%m-%d")
        except ValueError:
            return False
        days = self._practice_days.setdefault(stream_id, [])
        if day_value in days:
            return False
        days.append(day_value)
        days.sort()
        if len(days) > PRACTICE_DAY_LIMIT:
            del days[:-PRACTICE_DAY_LIMIT]
        return True

    def _mark_practice_day(self, stream_id: str) -> None:
        if self._add_practice_day(stream_id):
            self._save_state()

    def _set_active(self, stream_id: str, active: bool) -> None:
        self._ensure_state_loaded()
        if active:
            self._active[stream_id] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if stream_id not in self._session_levels:
                self._session_levels[stream_id] = {"score": DEFAULT_DIFFICULTY, "turns": 0}
                history = self._level_history.setdefault(stream_id, [])
                history.append({"ts": round(time.time(), 3), "score": DEFAULT_DIFFICULTY, "turns": 0})
                if len(history) > LEVEL_HISTORY_LIMIT:
                    del history[:-LEVEL_HISTORY_LIMIT]
            self._last_stream_id = stream_id
        else:
            self._active.pop(stream_id, None)
        self._save_state()

    def _get_level_entry(self, stream_id: str) -> dict[str, Any]:
        self._ensure_state_loaded()
        raw_entry = self._session_levels.get(stream_id)
        entry = normalize_level_entry(raw_entry)
        if entry is None:
            return {"score": DEFAULT_DIFFICULTY, "turns": 0}
        return dict(entry)

    @staticmethod
    def _difficulty_step(turns: int) -> float:
        return difficulty_step(turns)

    def _apply_requested_difficulty(self, stream_id: str, raw_difficulty: Any) -> dict[str, Any]:
        """按轮次上限更新并持久化会话难度；无法判断时保持当前难度、不计轮数。"""
        self._ensure_state_loaded()
        changed = self._add_practice_day(stream_id)
        if self._last_stream_id != stream_id:
            self._last_stream_id = stream_id
            changed = True
        entry = self._get_level_entry(stream_id)
        history = self._level_history.setdefault(stream_id, [])
        if not history:
            baseline_ts = iso_to_ts(self._active.get(stream_id)) or time.time()
            history.append({"ts": round(baseline_ts, 3), "score": entry["score"], "turns": entry["turns"]})
            changed = True
        target = parse_requested_difficulty(raw_difficulty)
        if target is not None:
            score = entry["score"]
            turns = entry["turns"]
            step = difficulty_step(turns)
            delta = max(-step, min(step, target - score))
            new_score = round(min(MAX_DIFFICULTY, max(MIN_DIFFICULTY, score + delta)), 1)
            new_entry = {"score": new_score, "turns": turns + 1}
            self._session_levels[stream_id] = new_entry
            if new_score != score:
                history.append({"ts": round(time.time(), 3), "score": new_score, "turns": turns + 1})
                if len(history) > LEVEL_HISTORY_LIMIT:
                    del history[:-LEVEL_HISTORY_LIMIT]
                LOGGER.info(
                    "会话英语难度更新: stream=%s %.1f -> %.1f (turn %d)",
                    stream_id, score, new_score, turns + 1,
                )
            entry = dict(new_entry)
            changed = True
        if changed:
            self._save_state()
        return entry

    def _practice_stats(self, stream_id: str, now_ts: float | None = None) -> dict[str, Any]:
        self._ensure_state_loaded()
        return compute_practice_stats(
            self._practice_days.get(stream_id, []),
            self._level_history.get(stream_id, []),
            active=stream_id in self._active,
            fallback_score=float(self._get_level_entry(stream_id)["score"]),
            now_ts=now_ts,
        )

    def _ensure_report_loaded(self) -> None:
        if self._report_loaded:
            return
        self._report_loaded = True
        self._migrate_legacy_data()
        try:
            path = self._report_file()
            if not path.is_file():
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            reports_map = raw.get("reports")
            if isinstance(reports_map, dict):
                for key, value in reports_map.items():
                    stream_id = str(key or "").strip()
                    entry = normalize_report_entry(value, fallback_stream_id=stream_id)
                    if entry is not None:
                        self._reports[entry["stream_id"] or stream_id] = entry
            legacy = normalize_report_entry(raw)
            if legacy is not None:
                self._report = legacy
                if legacy["stream_id"] and legacy["stream_id"] not in self._reports:
                    self._reports[legacy["stream_id"]] = legacy
            elif self._reports:
                self._report = max(self._reports.values(), key=lambda item: float(item.get("generated_at") or 0))
        except Exception:
            LOGGER.exception("读取英语水平分析缓存失败，已备份损坏文件并将在下次生成时重试")
            backup_corrupt_file(self._report_file())
            self._report = {}
            self._reports = {}

    def _get_report(self, stream_id: str = "") -> dict[str, Any]:
        self._ensure_report_loaded()
        target = str(stream_id or "").strip()
        if target:
            entry = self._reports.get(target)
            if isinstance(entry, dict):
                return entry
            if self._report and str(self._report.get("stream_id") or "").strip() == target:
                return self._report
            return {}
        return self._report if isinstance(self._report, dict) else {}

    def _has_report(self, stream_id: str = "") -> bool:
        report = self._get_report(stream_id)
        return bool(str(report.get("report") or "").strip())

    def _save_report(self) -> None:
        try:
            self._prune_tracked_streams()
            payload: dict[str, Any] = dict(self._report) if isinstance(self._report, dict) else {}
            payload["version"] = 2
            payload["reports"] = self._reports
            self._schedule_json_write("report", self._report_file(), payload)
        except Exception:
            LOGGER.exception("保存英语水平分析缓存失败")

    async def _fetch_window_messages(self, stream_id: str, start_ts: float, end_ts: float) -> list[Any]:
        result = await self.ctx.message.get_by_time_in_chat(
            stream_id,
            start_ts,
            end_ts,
            limit=REPORT_MAX_MESSAGES,
            limit_mode="latest",
            filter_mai=True,
            filter_command=True,
            include_binary_data=False,
        )
        if isinstance(result, list):
            return result
        if not isinstance(result, dict) or result.get("success") is not True:
            error = result.get("error") if isinstance(result, dict) else "消息查询返回格式异常"
            raise RuntimeError(str(error or "消息查询失败"))
        messages = result.get("messages")
        if not isinstance(messages, list):
            raise RuntimeError("消息查询返回格式异常")
        return messages

    def _apply_report_score(self, stream_id: str, suggested_score: float, sample_limited: bool) -> dict[str, Any]:
        """根据水平分析给出的综合估分自动平滑校准当前英语水平，并记入成长曲线。"""
        self._ensure_state_loaded()
        current = self._get_level_entry(stream_id)
        old_score = float(current["score"])
        turns = int(current["turns"])
        if turns <= 0 and not sample_limited:
            new_score = suggested_score
        elif turns <= 0:
            delta = max(-1.2, min(1.2, (suggested_score - old_score) * 0.6))
            new_score = round(min(MAX_DIFFICULTY, max(MIN_DIFFICULTY, old_score + delta)), 1)
        else:
            weight = 0.25 if sample_limited else 0.45
            max_step = 0.6 if sample_limited else 1.5
            delta = max(-max_step, min(max_step, (suggested_score - old_score) * weight))
            new_score = round(min(MAX_DIFFICULTY, max(MIN_DIFFICULTY, old_score + delta)), 1)
        entry = {"score": new_score, "turns": max(turns, 1)}
        self._session_levels[stream_id] = entry
        history = self._level_history.setdefault(stream_id, [])
        history.append({"ts": round(time.time(), 3), "score": new_score, "turns": entry["turns"]})
        if len(history) > LEVEL_HISTORY_LIMIT:
            del history[:-LEVEL_HISTORY_LIMIT]
        self._last_stream_id = stream_id
        self._save_state()
        return entry

    def _known_stream_ids(self) -> list[str]:
        """收集所有出现过的会话 ID，按活跃状态与最近使用排序。"""
        self._ensure_state_loaded()
        self._ensure_report_loaded()
        seen: list[str] = []
        for source in (
            [self._last_stream_id] if self._last_stream_id else [],
            list(self._active.keys()),
            list(self._session_levels.keys()),
            list(self._practice_days.keys()),
            list(self._reports.keys()),
        ):
            for sid in source:
                sid = str(sid or "").strip()
                if sid and sid not in seen:
                    seen.append(sid)
        seen.sort(key=lambda sid: (0 if sid in self._active else 1, sid != self._last_stream_id))
        return seen

    def _resolve_panel_stream_id(self, requested: str = "") -> str:
        self._ensure_state_loaded()
        candidate = str(requested or "").strip()
        if candidate:
            return candidate
        if self._last_stream_id.strip():
            return self._last_stream_id.strip()
        known = self._known_stream_ids()
        return known[0] if known else ""

    async def _refresh_stream_labels(self, force: bool = False) -> None:
        try:
            known = self._known_stream_ids()
            if not known:
                return
            now = time.time()
            if (
                not force
                and now - self._stream_labels_checked_at < STREAM_LABEL_REFRESH_SEC
                and all(self._stream_labels.get(sid) for sid in known)
            ):
                return
            self._stream_labels_checked_at = now
            streams: list[Any] = []
            for platform in ("all_platforms", "qq"):
                try:
                    result = await self.ctx.call_capability(
                        "chat.get_all_streams", timeout_ms=3000, platform=platform
                    )
                except Exception as exc:
                    LOGGER.debug("读取会话列表失败 (platform=%s): %s", platform, exc)
                    continue
                candidate = result.get("streams") if isinstance(result, Mapping) else result
                if isinstance(candidate, list) and candidate:
                    streams = candidate
                    break
            if not streams:
                return
            known_set = set(known)
            changed = False
            for info in streams:
                if not isinstance(info, Mapping):
                    continue
                sid = str(info.get("session_id") or info.get("stream_id") or "").strip()
                if not sid or sid not in known_set:
                    continue
                label = build_stream_label(info)[:40]
                if label and self._stream_labels.get(sid) != label:
                    self._stream_labels[sid] = label
                    changed = True
            if changed:
                self._save_state()
        except Exception:
            LOGGER.debug("刷新会话友好名称异常", exc_info=True)

    def _session_summaries(self) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for sid in self._known_stream_ids():
            level = normalize_level_entry(self._session_levels.get(sid))
            days = self._practice_days.get(sid) or []
            summaries.append(
                {
                    "stream_id": sid,
                    "label": self._stream_labels.get(sid) or short_stream_label(sid),
                    "active": sid in self._active,
                    "score": float(level["score"]) if level is not None else None,
                    "last_day": days[-1] if days else "",
                }
            )
        return summaries

    def _recent_level_history(self, stream_id: str, limit: int = 30) -> list[dict[str, float]]:
        records: list[dict[str, Any]] = []
        for raw in self._level_history.get(stream_id, []):
            record = normalize_history_record(raw)
            if record is not None:
                records.append(record)
        records.sort(key=lambda item: item["ts"])
        return [{"ts": float(item["ts"]), "score": float(item["score"])} for item in records[-limit:]]

    async def _generate_report_impl(self, trigger: str, target_stream_id: str = "") -> None:
        stream_id = (target_stream_id or self._last_stream_id).strip()
        if not stream_id:
            return
        end_ts = time.time()
        best_collected: dict[str, Any] | None = None
        best_start_ts = end_ts - REPORT_WINDOW_SEC
        best_label = "近 24 小时"
        best_count = 0
        for window_sec, window_label in REPORT_WINDOWS:
            start_ts = end_ts - window_sec
            raw_messages = await self._fetch_window_messages(stream_id, start_ts, end_ts)
            collected = collect_english_messages(raw_messages, start_ts, end_ts)
            cur_count = int(collected["message_count"])
            cur_words = int(collected["word_count"])
            if cur_count > best_count:
                best_collected = collected
                best_start_ts = start_ts
                best_label = window_label
                best_count = cur_count
            if cur_count >= REPORT_MIN_MESSAGES and cur_words >= REPORT_MIN_WORDS:
                break
        if best_collected is None or best_count <= 0:
            self._report_notices[stream_id] = "过去 7 天暂无英文对话，先开启英语模式聊几轮，再点击“立即生成分析”。"
            return
        start_ts = best_start_ts
        window_label = best_label
        message_count = int(best_collected["message_count"])
        word_count = int(best_collected["word_count"])
        sample_limited = message_count < REPORT_MIN_MESSAGES or word_count < REPORT_MIN_WORDS
        prompt = build_report_prompt(best_collected, start_ts, end_ts, sample_limited, window_label)
        try:
            result = await self.ctx.llm.generate(prompt, temperature=0.3, max_tokens=1200)
        except Exception as exc:
            raise RuntimeError(f"分析模型调用失败：{exc}") from exc
        if not isinstance(result, dict) or result.get("success") is not True:
            error = result.get("error") if isinstance(result, dict) else "返回格式异常"
            raise RuntimeError(f"分析模型返回失败：{error or '未知错误'}")
        raw_output = str(result.get("response") or result.get("content") or "").strip()
        if not raw_output:
            raise RuntimeError("分析模型返回空结果")
        suggested_score, report_text = parse_report_output(raw_output)
        if not report_text:
            raise RuntimeError("分析模型返回空结果")
        if len(report_text) > 1600:
            report_text = report_text[:1600].rstrip() + "…"
        if suggested_score is not None:
            last_line = str(best_collected["lines"][-1]) if best_collected.get("lines") else ""
            sample_fingerprint = f"{window_label}|{message_count}|{word_count}|{last_line[:120]}"
            prev_report = self._get_report(stream_id)
            prev_fp = str(prev_report.get("sample_fingerprint") or "").strip()
            should_apply = (sample_fingerprint != prev_fp) if prev_fp else (prev_report.get("suggested_score") is None)
            if should_apply:
                self._apply_report_score(stream_id, suggested_score, sample_limited)
        else:
            last_line = str(best_collected["lines"][-1]) if best_collected.get("lines") else ""
            sample_fingerprint = f"{window_label}|{message_count}|{word_count}|{last_line[:120]}"
        entry = {
            "generated_at": end_ts,
            "window_start": start_ts,
            "window_end": end_ts,
            "window_label": window_label,
            "stream_id": stream_id,
            "english_message_count": message_count,
            "english_word_count": word_count,
            "sample_limited": sample_limited,
            "suggested_score": suggested_score,
            "sample_fingerprint": sample_fingerprint,
            "report": report_text,
        }
        self._report = entry
        self._reports[stream_id] = entry
        self._report_notices.pop(stream_id, None)
        self._report_errors.pop(stream_id, None)
        self._save_report()
        LOGGER.info(
            "英语水平分析已生成: trigger=%s stream=%s window=%s messages=%d words=%d sample_limited=%s score=%s",
            trigger, stream_id, window_label, message_count, word_count, sample_limited, suggested_score,
        )

    async def _run_report_generation(self, trigger: str, stream_id: str = "") -> None:
        self._ensure_state_loaded()
        self._ensure_report_loaded()
        target = self._resolve_panel_stream_id(stream_id)
        if not target:
            return
        current_task = asyncio.current_task()
        try:
            async with self._report_lock:
                self._report_busy_streams.add(target)
                self._report_errors.pop(target, None)
                try:
                    await self._generate_report_impl(trigger, target_stream_id=target)
                except Exception as exc:
                    LOGGER.warning("生成英语水平分析失败: %s", exc)
                    self._report_errors[target] = "本次分析没有成功，可能是 MaiBot 的模型暂时不可用，请稍后再试。"
        finally:
            self._report_busy_streams.discard(target)
            if current_task is not None and self._report_tasks.get(target) is current_task:
                self._report_tasks.pop(target, None)

    def _start_report_task(self, trigger: str, stream_id: str = "") -> bool:
        target = self._resolve_panel_stream_id(stream_id)
        if not target:
            return False
        existing = self._report_tasks.get(target)
        task_running = existing is not None and not existing.done()
        if target in self._report_busy_streams or task_running:
            return False
        self._report_busy_streams.add(target)
        self._report_errors.pop(target, None)
        self._report_notices.pop(target, None)
        self._report_last_attempt[target] = time.time()
        self._report_tasks[target] = asyncio.create_task(self._run_report_generation(trigger, target))
        return True

    def _maybe_trigger_lazy_report(self, stream_id: str = "") -> None:
        """用户打开 WebUI 面板且报告缺失或超过 24 小时时按需触发，避免后台无人查看时消耗 LLM 额度。"""
        self._ensure_state_loaded()
        self._ensure_report_loaded()
        target = self._resolve_panel_stream_id(stream_id)
        if not target:
            return
        if target not in self._active and not self._practice_days.get(target):
            return
        now = time.time()
        last_attempt = self._report_last_attempt.get(target, 0.0)
        if last_attempt and now - last_attempt < REPORT_AUTO_COOLDOWN_SEC:
            return
        current_report = self._get_report(target)
        generated_at = float(current_report.get("generated_at") or 0)
        if not self._has_report(target) or now - generated_at >= REPORT_WINDOW_SEC:
            self._start_report_task("auto", target)

    def _report_panel_payload(self, stream_id: str = "") -> dict[str, Any]:
        self._ensure_state_loaded()
        self._ensure_report_loaded()
        target = self._resolve_panel_stream_id(stream_id)
        report = self._get_report(target)
        has_report = bool(str(report.get("report") or "").strip())
        generated_at = float(report.get("generated_at") or 0)
        stamp = datetime.fromtimestamp(generated_at).strftime("%m-%d %H:%M") if generated_at > 0 else ""
        window_label = str(report.get("window_label") or "近 24 小时").strip() if has_report else "近期"
        count = int(report.get("english_message_count") or 0) if has_report else 0
        words = int(report.get("english_word_count") or 0) if has_report else 0
        sample_limited = bool(report.get("sample_limited")) if has_report else False
        notice = self._report_notices.get(target, "") if target else ""
        error = self._report_errors.get(target, "") if target else ""
        busy = bool(target and target in self._report_busy_streams)
        if has_report:
            updated_text = f"{window_label} · 更新于 {stamp}" if stamp else window_label
            report_text = str(report.get("report") or "").strip()
        elif notice:
            updated_text = "暂无分析"
            report_text = notice
        elif error:
            updated_text = "暂无分析"
            report_text = error
        elif not target:
            updated_text = "暂无分析"
            report_text = "尚未开始英语陪练，暂无分析。"
        else:
            updated_text = "暂无分析"
            report_text = "暂无分析，点击“立即生成分析”可自动按近 24 小时 / 3 天 / 7 天评估英语水平。"
        status_parts: list[str] = []
        if sample_limited and has_report:
            status_parts.append("样本较少，仅为初步观察")
        if notice and notice != report_text:
            status_parts.append(notice)
        if error and error != report_text:
            status_parts.append(error)
        if busy:
            status_parts.append("正在分析近期的英语对话并校准水平…")
        level_active = bool(target) and target in self._active
        saved_level = normalize_level_entry(self._session_levels.get(target)) if target else None
        level_score: float | None = None
        level_turns = 0
        if level_active:
            level = self._get_level_entry(target)
            level_score = float(level["score"])
            level_turns = int(level["turns"])
            level_text = f"{level_score:.1f} / 10"
            if level_turns <= 0:
                level_note = "英语模式进行中 · 初始 4.0 / 10，随对话逐轮调整"
            else:
                level_note = f"英语模式进行中 · 已随对话调整难度 {level_turns} 次"
        elif saved_level is not None:
            level_score = float(saved_level["score"])
            level_turns = int(saved_level["turns"])
            level_text = f"{level_score:.1f} / 10"
            level_note = "已保留上次难度，重新开启后无缝延续"
        else:
            level_text = "—"
            level_note = "开始陪练后自动校准 1–10 连续难度"
        practice = self._practice_stats(target)
        _, voice_text = self._voice_status()
        stream_label = (self._stream_labels.get(target) or short_stream_label(target)) if target else ""
        return {
            "stream_id": target,
            "stream_label": stream_label,
            "voice_text": voice_text,
            "sessions": self._session_summaries(),
            "has_report": has_report,
            "window_label": window_label,
            "message_count": count,
            "word_count": words,
            "updated_text": updated_text,
            "report_text": report_text,
            "status_text": " · ".join(status_parts),
            "busy": busy,
            "level_active": level_active,
            "level_score": level_score,
            "level_turns": level_turns,
            "level_text": level_text,
            "level_note": level_note,
            "streak_days": practice["streak_days"],
            "streak_text": practice["streak_text"],
            "practice_dates": practice["practice_dates"],
            "growth_text": practice["growth_text"],
            "level_history": self._recent_level_history(target),
        }

    @API("english_practice_panel", description="查看近期英语水平分析面板", version="1")
    async def panel_report_state(self, stream_id: str = "") -> dict[str, Any]:
        await self._refresh_stream_labels()
        self._maybe_trigger_lazy_report(stream_id)
        return self._report_panel_payload(stream_id)

    @API("english_practice_generate", description="立即生成近期英语水平分析", version="1")
    async def panel_generate_report(self, stream_id: str = "") -> dict[str, Any]:
        self._ensure_state_loaded()
        self._ensure_report_loaded()
        # WebUI 调用限时 10 秒，分析在后台执行，页面通过轮询读取完成状态。
        started = self._start_report_task("manual", stream_id)
        payload = self._report_panel_payload(stream_id)
        payload["started"] = started
        return payload

    @API("english_practice_set_level", description="在 WebUI 手动调整或重置指定会话的英语难度", version="1")
    async def panel_set_level(self, stream_id: str = "", score: Any = None) -> dict[str, Any]:
        self._ensure_state_loaded()
        target = self._resolve_panel_stream_id(stream_id)
        parsed = clamp_difficulty(score)
        if target and parsed is not None:
            current = self._get_level_entry(target)
            turns = int(current["turns"])
            # 手动微调只改变当前生效难度，不写入成长历史，避免点击按钮污染成长曲线与近 7 天变化。
            self._session_levels[target] = {"score": parsed, "turns": turns}
            self._last_stream_id = target
            self._save_state()
        return self._report_panel_payload(target)

    @API("english_practice_toggle", description="在 WebUI 开启或结束指定会话的英语陪练模式", version="1")
    async def panel_toggle_mode(self, stream_id: str = "", active: Any = False) -> dict[str, Any]:
        self._ensure_state_loaded()
        target = self._resolve_panel_stream_id(stream_id)
        if isinstance(active, str):
            enabled = active.strip().lower() in ("1", "true", "yes", "on")
        else:
            enabled = bool(active)
        if target:
            self._set_active(target, enabled)
        return self._report_panel_payload(target)

    def _skip_replyer(self, reply_has_voice: bool | None = None) -> bool:
        """英语模式是否走 english_say 直发链路（内置语音合成需要在回复链路里由 reply 附带语音）。"""
        if not bool(self._plugin_setting("skip_replyer", False)):
            return False
        return self._effective_voice_backend(reply_has_voice) != "builtin"

    @staticmethod
    def _send_result_ok(result: Any) -> bool:
        if isinstance(result, dict):
            return result.get("sent") is True
        return result is True

    async def _send_text(self, text: str, stream_id: str) -> tuple[bool, str]:
        try:
            result = await self.ctx.send.text(
                text, stream_id, sync_to_maisaka_history=True, return_details=True,
            )
        except Exception as exc:
            return False, str(exc) or type(exc).__name__
        if self._send_result_ok(result):
            return True, ""
        return False, "文字发送结果未确认"

    async def _send_voice_audio(
        self, audio_base64: str, stream_id: str, *, display_text: str = "", already_sent_text: bool = False
    ) -> tuple[bool, str]:
        """发送语音插件返回的音频（base64）。返回音频型接口由本插件负责投递。"""
        try:
            result = await self.ctx.send.custom(
                "voice",
                audio_base64,
                stream_id,
                processed_plain_text=display_text,
                sync_to_maisaka_history=not already_sent_text,
                return_details=True,
            )
        except Exception as exc:
            return False, str(exc) or type(exc).__name__
        if self._send_result_ok(result):
            return True, ""
        return False, "语音发送结果未确认"

    @Tool(
        START_TOOL,
        description=(
            "当用户想开始或进入英语陪练模式时调用：例如让陪你练英语、学英语、练口语、用英文聊天。"
            "进入后你会用英文回复并按英语陪练方式交流。只是随口问一个英文词句的意思时不要调用。"
        ),
        core_tool=True,
        visibility="visible",
        timeout_ms=15000,
    )
    async def handle_english_mode_start(self, stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        del kwargs
        if not bool(self._plugin_setting("enabled", True)):
            return {"success": False, "error": "和麦麦一起学英语插件已停用。"}
        stream_id = str(stream_id or "").strip()
        if not stream_id:
            return {"success": False, "error": "缺少当前会话，无法开启英语模式。"}
        self._set_active(stream_id, True)
        LOGGER.info("已进入英语陪练模式: %s", stream_id)
        return {
            "success": True,
            "active": True,
            "outcome": "english_mode_started",
            "message": "英语陪练模式已开启，请用英文回复用户。",
        }

    @Tool(
        STOP_TOOL,
        description=(
            "当用户明确表示不想继续英语练习、想结束、累了不学了或想恢复正常聊天时调用，退出英语陪练模式。"
            "用户只是换了个话题继续聊时不要调用。"
        ),
        core_tool=True,
        visibility="visible",
        timeout_ms=15000,
    )
    async def handle_english_mode_stop(self, stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        del kwargs
        stream_id = str(stream_id or "").strip()
        if not stream_id:
            return {"success": False, "error": "缺少当前会话，无法退出英语模式。"}
        self._set_active(stream_id, False)
        LOGGER.info("已退出英语陪练模式: %s", stream_id)
        return {
            "success": True,
            "active": False,
            "outcome": "english_mode_stopped",
            "message": "已退出英语陪练模式，可以恢复正常聊天了。",
        }

    async def _call_audio_fetch_api(self, fetch_api: str, audio_ref: str) -> tuple[str, str]:
        """按块读取语音插件返回的音频引用，解码拼接原始字节后再编码为完整 base64 音频。"""
        offset = 0
        audio_bytes = bytearray()
        fetch_version = lookup_api_version(self._api_catalog, fetch_api)
        for _ in range(AUDIO_FETCH_MAX_ROUNDS):
            try:
                result = await self.ctx.call_capability(
                    "api.call",
                    timeout_ms=120000,
                    api_name=fetch_api,
                    version=fetch_version,
                    args={"audio_id": audio_ref, "offset": offset, "limit": AUDIO_FETCH_CHUNK_LIMIT},
                )
            except Exception as exc:
                return "", str(exc) or type(exc).__name__
            chunk, eof, next_offset, error = extract_audio_chunk(result)
            if error:
                return "", error
            if not chunk and not eof:
                return "", "读取音频失败：接口没有返回音频数据"
            decoded_len = 0
            if chunk:
                compact = re.sub(r"\s+", "", chunk)
                try:
                    decoded = base64.b64decode(compact, validate=True)
                except (binascii.Error, ValueError):
                    return "", "读取音频失败：分块音频编码无效"
                decoded_len = len(decoded)
                audio_bytes.extend(decoded)
                if len(audio_bytes) > AUDIO_FETCH_MAX_BYTES:
                    return "", "音频数据过大，已停止读取"
            if eof:
                break
            offset = next_offset if next_offset > offset else offset + max(decoded_len, 1)
        else:
            return "", "读取音频失败：分块过多"
        if not audio_bytes:
            return "", "读取音频失败：音频为空"
        return base64.b64encode(bytes(audio_bytes)).decode("ascii"), ""

    async def _resolve_synth_audio(
        self, spec: VoiceApiSpec, api_result: Any
    ) -> tuple[str, str]:
        """从返回音频型接口的结果里拿到 base64 音频（内联或通过 get_audio 类接口分块读取）。"""
        inline = extract_audio_base64(api_result)
        if inline:
            return inline, ""
        reference = extract_audio_reference(api_result)
        if not reference:
            error = "语音插件 API 未返回音频"
            if isinstance(api_result, dict):
                raw = api_result.get("error")
                if isinstance(raw, dict):
                    raw = raw.get("message") or raw.get("code")
                error = str(raw or "").strip() or error
            return "", error
        fetch_api = find_audio_fetch_api(self._api_catalog, spec.api_name)
        if not fetch_api:
            return "", "语音插件只返回了音频引用，但没找到读取音频的接口"
        return await self._call_audio_fetch_api(fetch_api, reference)

    @Tool(
        SAY_TOOL,
        description="英语陪练直发工具：发送最终英文回复，并按配置发送纠错句与语音（具体规则见系统提示）。",
        parameters={
            "correction": {
                "type": "string",
                "description": "可选：对方最新英文有错时填正确英文句子（不加前缀或解释），无错留空。",
                "maxLength": 500,
            },
            "text": {
                "type": "string",
                "description": "直接发给对方的英文回复正文（不含纠错句）。",
                "required": True,
            },
            "instruct": {
                "type": "string",
                "description": "每次发语音都根据 text 的情绪用简短英文描述轻度语气或节奏（如 warm and relaxed），不要描述年龄、口音或音色；纯客观播报留空。",
                "required": True,
                "maxLength": 500,
            },
            "difficulty": {
                "type": "number",
                "description": "可选：本轮目标难度（1–10，可带小数）；无法判断时留空。",
                "minimum": 1,
                "maximum": 10,
            },
        },
        core_tool=True,
        visibility="visible",
        timeout_ms=150000,
    )
    async def handle_english_say(
        self,
        text: str = "",
        instruct: str = "",
        correction: str = "",
        difficulty: Any = None,
        stream_id: str = "",
        group_id: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        stream_id = str(stream_id or kwargs.get("stream_id") or kwargs.get("session_id") or "").strip()
        group_id = str(group_id or kwargs.get("group_id") or "").strip()
        if not bool(self._plugin_setting("enabled", True)):
            return {"success": False, "outcome": "failed", "error": "和麦麦一起学英语插件已停用。", "stop_after_execution": False}
        if not stream_id:
            return {"success": False, "outcome": "failed", "error": "缺少当前会话，无法发送英语回复。", "stop_after_execution": False}
        pending_ts = self._direct_say_pending.get(stream_id, 0.0)
        is_pending_direct = bool(pending_ts and time.time() - pending_ts <= 300)
        if not self._skip_replyer() and not is_pending_direct:
            return {"success": False, "outcome": "failed", "error": "当前未开启跳过 Replyer，请使用 reply。", "stop_after_execution": False}
        if not self._is_active(stream_id):
            return {"success": False, "outcome": "failed", "error": "当前会话未处于英语陪练模式。", "stop_after_execution": False}
        body = str(text or "").strip()
        if not body:
            return {"success": False, "outcome": "failed", "error": "英文回复正文不能为空。", "stop_after_execution": False}
        instruct = instruct[:500] if isinstance(instruct, str) else ""

        correction_text = ""
        if bool(self._plugin_setting("correct_first", True)) and isinstance(correction, str):
            correction_text = correction.strip()[:500]

        spec = self._resolve_plugin_spec()
        strip_tags = spec.audio_tags_strip if spec is not None else ()
        display_correction = (
            strip_audio_tags(correction_text, strip_tags) or correction_text
            if (correction_text and strip_tags)
            else correction_text
        )
        sent_correction = False
        if correction_text:
            sent_correction, correction_error = await self._send_text(display_correction, stream_id)
            if not sent_correction:
                LOGGER.warning("english_say 发送纠错句失败：%s", correction_error)
                return {
                    "success": False, "outcome": "failed",
                    "sent_correction": False, "sent_text": False, "sent_voice": False,
                    "error": f"发送纠错句失败：{correction_error}",
                    "stop_after_execution": False,
                }

        if not self._api_catalog and self._voice_backend_mode() in ("auto", "plugin"):
            await self._refresh_voice_choices_once()
        spec = self._resolve_plugin_spec()
        strip_tags = spec.audio_tags_strip if spec is not None else ()
        display_body = (strip_audio_tags(body, strip_tags) or body) if strip_tags else body
        backend = self._effective_voice_backend(spec=spec) if self._voice_backend_mode() != "off" else "off"
        if backend != "plugin" or spec is None:
            sent, error = await self._send_text(display_body, stream_id)
            if sent:
                level = self._apply_requested_difficulty(stream_id, difficulty)
                LOGGER.info("english_say 已发送文字: %s", stream_id)
                return {
                    "success": True, "outcome": "sent",
                    "sent_correction": sent_correction, "sent_text": True, "sent_voice": False,
                    "difficulty": level["score"],
                    "stop_after_execution": True,
                }
            LOGGER.warning("english_say 发送文字失败：%s", error)
            prefix = "纠错句已发送，但" if sent_correction else ""
            return {
                "success": False, "outcome": "failed",
                "sent_correction": sent_correction, "sent_text": False, "sent_voice": False,
                "error": f"{prefix}发送文字失败：{error}", "stop_after_execution": False,
            }

        voice_with_text = bool(self._plugin_setting("voice_with_text", True))
        voice_value = str(self._plugin_setting("voice", FOLLOW_VOICE) or FOLLOW_VOICE).strip()
        voice_override = "" if voice_value == FOLLOW_VOICE else voice_value
        speed_value = self._plugin_setting("speed", 1.0)
        if isinstance(speed_value, bool) or not isinstance(speed_value, (int, float)):
            speed_value = 1.0
        speech_text = f"{correction_text}\n{body}" if correction_text else body

        # 返回音频型的接口不会自己发文字；自己发送型接口只有在明确支持 with_text 控制时，
        # 才在有纠错句时由本插件先发正文、并向语音接口传 with_text=False，避免不支持 with_text 的插件双发文字。
        reply_text_sent = False
        reply_text_error = ""
        can_suppress_api_text = spec.kind == "synth" or (spec.supports_with_text and bool(spec.param_map.get("with_text", "with_text")))
        send_text_ourselves = voice_with_text and (spec.kind == "synth" or (bool(correction_text) and can_suppress_api_text))
        if send_text_ourselves:
            reply_text_sent, reply_text_error = await self._send_text(display_body, stream_id)
            if not reply_text_sent:
                LOGGER.warning("english_say 正文文字发送失败，继续尝试语音：%s", reply_text_error)

        api_with_text = voice_with_text and not correction_text and spec.kind == "send"
        try:
            api_result = await self._call_voice_api_with_speed_fallback(
                spec,
                stream_id=stream_id,
                text=speech_text,
                with_text=api_with_text,
                instruct=instruct,
                voice=voice_override,
                speed=float(speed_value),
                group_id=group_id,
            )
            api_error = ""
        except Exception as exc:
            api_result = None
            api_error = str(exc) or type(exc).__name__
            LOGGER.warning("english_say 调用语音插件 API 失败，准备回退文字：%s", exc)

        if isinstance(api_result, dict) and spec.kind == "send":
            ok, payload, parsed_error = normalize_result_payload(api_result)
            nested_failed = self._send_receipt_failed(payload)
            api_sent_text = payload.get("sent_text") is True
            api_sent_voice = payload.get("sent_voice") is True
            explicit_flags = ("sent_text" in payload) or ("sent_voice" in payload)
            sent_text = reply_text_sent or api_sent_text
            if ok is True and not nested_failed and not explicit_flags:
                sent_voice = True
                sent_text = reply_text_sent or api_with_text
                level = self._apply_requested_difficulty(stream_id, difficulty)
                LOGGER.info(
                    "english_say 已发送: stream=%s sent_correction=%s sent_text=%s sent_voice=%s",
                    stream_id, sent_correction, sent_text, sent_voice,
                )
                return {
                    "success": True, "outcome": "sent",
                    "sent_correction": sent_correction, "sent_text": sent_text, "sent_voice": sent_voice,
                    "difficulty": level["score"],
                    "stop_after_execution": True,
                }
            if ok is True and not nested_failed and (sent_text or api_sent_voice):
                level = self._apply_requested_difficulty(stream_id, difficulty)
                LOGGER.info(
                    "english_say 已发送: stream=%s sent_correction=%s sent_text=%s sent_voice=%s",
                    stream_id, sent_correction, sent_text, api_sent_voice,
                )
                return {
                    "success": True, "outcome": "sent",
                    "sent_correction": sent_correction, "sent_text": sent_text, "sent_voice": api_sent_voice,
                    "difficulty": level["score"],
                    "stop_after_execution": True,
                }
            if not nested_failed and (api_sent_text or api_sent_voice):
                level = self._apply_requested_difficulty(stream_id, difficulty)
                LOGGER.warning("english_say 语音插件 API 返回异常但已有内容发出：%s", parsed_error or payload.get("error"))
                return {
                    "success": True, "outcome": "sent",
                    "sent_correction": sent_correction, "sent_text": sent_text, "sent_voice": api_sent_voice,
                    "difficulty": level["score"],
                    "stop_after_execution": True,
                }
            if nested_failed:
                api_error = parsed_error or "语音发送回执未确认"
            else:
                api_error = parsed_error or str(payload.get("error") or "语音插件 API 返回失败")
        elif isinstance(api_result, dict) and spec.kind == "synth":
            audio_base64, audio_error = await self._resolve_synth_audio(spec, api_result)
            if audio_base64:
                display_speech = (strip_audio_tags(speech_text, strip_tags) or speech_text) if strip_tags else speech_text
                sent_voice, voice_error = await self._send_voice_audio(
                    audio_base64,
                    stream_id,
                    display_text=display_speech,
                    already_sent_text=reply_text_sent,
                )
                if sent_voice:
                    level = self._apply_requested_difficulty(stream_id, difficulty)
                    LOGGER.info(
                        "english_say 已发送: stream=%s sent_correction=%s sent_text=%s sent_voice=True",
                        stream_id, sent_correction, reply_text_sent,
                    )
                    return {
                        "success": True, "outcome": "sent",
                        "sent_correction": sent_correction, "sent_text": reply_text_sent, "sent_voice": True,
                        "difficulty": level["score"],
                        "stop_after_execution": True,
                    }
                api_error = voice_error or "语音发送结果未确认"
            else:
                api_error = audio_error or "语音插件 API 未返回音频"
        elif api_result is not None:
            api_error = f"语音插件 API 返回异常：{type(api_result).__name__}"
        elif not api_error:
            api_error = "语音插件 API 无响应"

        LOGGER.warning("english_say 语音未发出，回退发送文字：%s", api_error)
        if reply_text_sent:
            level = self._apply_requested_difficulty(stream_id, difficulty)
            LOGGER.info("english_say 正文文字已发送，不再重复回退: %s", stream_id)
            return {
                "success": True, "outcome": "text_fallback",
                "sent_correction": sent_correction, "sent_text": True, "sent_voice": False,
                "difficulty": level["score"],
                "stop_after_execution": True,
            }
        sent, text_error = await self._send_text(display_body, stream_id)
        if sent:
            level = self._apply_requested_difficulty(stream_id, difficulty)
            LOGGER.info("english_say 已回退发送文字: %s", stream_id)
            return {
                "success": True, "outcome": "text_fallback",
                "sent_correction": sent_correction, "sent_text": True, "sent_voice": False,
                "difficulty": level["score"],
                "stop_after_execution": True,
            }
        LOGGER.warning("english_say 文字回退失败：%s", text_error)
        prefix = "纠错句已发送，但" if sent_correction else ""
        return {
            "success": False, "outcome": "failed",
            "sent_correction": sent_correction, "sent_text": False, "sent_voice": False,
            "error": f"{prefix}语音发送失败：{api_error}；文字发送失败：{text_error}",
            "stop_after_execution": False,
        }

    def _difficulty_prompt_block(self, stream_id: str) -> str:
        entry = self._get_level_entry(stream_id)
        score = float(entry["score"])
        turns = int(entry["turns"])
        step = difficulty_step(turns)
        report = self._get_report(stream_id) if stream_id else {}
        report_stream = str(report.get("stream_id") or "").strip()
        generated_at = float(report.get("generated_at") or 0)
        report_text = " ".join(str(report.get("report") or "").split())
        report_summary = ""
        if (
            report_text
            and (not report_stream or report_stream == stream_id)
            and generated_at > 0
            and time.time() - generated_at <= REPORT_PROMPT_TTL_SEC
        ):
            report_summary = report_text[:360].rstrip() + "…" if len(report_text) > 360 else report_text
        return build_difficulty_prompt_block(
            score=score,
            turns=turns,
            step=step,
            report_summary=report_summary,
        )

    @staticmethod
    def _send_receipt_failed(payload: Mapping[str, Any]) -> bool:
        """检查嵌套的 send 回执（如 maimai-tts-plugin output=send 的 data.send.sent）。"""
        nested_send = payload.get("send")
        return isinstance(nested_send, Mapping) and nested_send.get("sent") is False

    @staticmethod
    def _is_voice_param_error(text: str) -> bool:
        lowered = str(text or "").lower()
        return any(
            token in lowered
            for token in (
                "invalid_parameter",
                "invalid parameter",
                "unexpected keyword",
                "got an unexpected",
                "unknown parameter",
                "unknown argument",
                "unrecognized argument",
                "typeerror",
                "unsupported parameter",
                "speed not supported",
                "does not support speed",
                "invalid speed",
                "参数错误",
                "无效参数",
                "不支持的参数",
                "不支持语速",
                "不支持 speed",
            )
        )

    @classmethod
    def _voice_call_param_error_text(cls, result: Any, exc: Exception | None) -> str:
        if exc is not None:
            text = str(exc) or type(exc).__name__
            return text if cls._is_voice_param_error(text) else ""
        if isinstance(result, Mapping):
            ok, payload, err_text = normalize_result_payload(result)
            if payload.get("sent_voice") is True or payload.get("sent_text") is True:
                return ""
            if ok is False:
                raw_err = result.get("error")
                err_code = str(raw_err.get("code") or "") if isinstance(raw_err, Mapping) else ""
                err_blob = f"{err_code} {err_text}".strip()
                if cls._is_voice_param_error(err_blob):
                    return err_text or err_code or "参数不兼容"
        return ""

    @staticmethod
    def _sanitize_english_instruct(spec: VoiceApiSpec | None, instruct: str) -> str:
        """英语模式下对支持 language 的插件保留纯英文语气，仅清空含中文的语气描述以防串味。"""
        cleaned = str(instruct or "").strip()[:500]
        if not cleaned:
            return ""
        if spec is not None and spec.supports_language and CJK_RE.search(cleaned):
            return ""
        return cleaned

    async def _call_voice_api_with_speed_fallback(
        self,
        spec: VoiceApiSpec,
        *,
        stream_id: str,
        text: str,
        with_text: bool,
        instruct: str,
        voice: str,
        speed: float,
        group_id: str,
    ) -> Any:
        """调用语音插件 API；遇到参数不兼容时依次回退原速、再精简为最小必需参数重试。"""
        effective_instruct = self._sanitize_english_instruct(spec, instruct)
        scope = "group" if group_id else "c2c"
        version = spec.version or "1"

        async def _invoke(call_args: dict[str, Any]) -> tuple[Any, Exception | None]:
            try:
                res = await self.ctx.call_capability(
                    "api.call",
                    timeout_ms=120000,
                    api_name=spec.api_name,
                    version=version,
                    args=call_args,
                )
                return res, None
            except Exception as exc:
                return None, exc

        current_args = build_api_args(
            spec,
            stream_id=stream_id,
            text=text,
            with_text=with_text,
            instruct=effective_instruct,
            voice=voice,
            speed=float(speed),
            language="en",
            scope=scope,
        )
        result, last_exc = await _invoke(current_args)

        err_reason = self._voice_call_param_error_text(result, last_exc)
        if err_reason and spec.supports_speed and abs(float(speed) - 1.0) > 1e-6:
            retry_args = build_api_args(
                spec,
                stream_id=stream_id,
                text=text,
                with_text=with_text,
                instruct=effective_instruct,
                voice=voice,
                speed=1.0,
                language="en",
                scope=scope,
            )
            if retry_args != current_args:
                LOGGER.warning(
                    "语音接口 %s 不支持语速参数 %.2f（%s），自动回退原速重试",
                    spec.api_name, float(speed), err_reason,
                )
                current_args = retry_args
                result, last_exc = await _invoke(current_args)
                err_reason = self._voice_call_param_error_text(result, last_exc)

        if err_reason:
            minimal_args = build_api_args(
                spec,
                stream_id=stream_id,
                text=text,
                with_text=with_text,
                instruct="",
                voice="",
                speed=1.0,
                language="",
                scope=scope,
                minimal=True,
            )
            if minimal_args != current_args:
                LOGGER.warning(
                    "语音接口 %s 参数不兼容（%s），自动精简为最小必需参数重试",
                    spec.api_name, err_reason,
                )
                result, last_exc = await _invoke(minimal_args)

        if last_exc is not None:
            raise last_exc
        return result

    def _english_mode_prompt(
        self,
        stream_id: str = "",
        proactive: bool = False,
        *,
        skip_mode: bool | None = None,
        backend: str | None = None,
    ) -> str:
        if skip_mode is None:
            skip_mode = self._skip_replyer()
        if backend is None:
            backend = self._effective_voice_backend()
        difficulty_block = "" if proactive else self._difficulty_prompt_block(stream_id)
        audio_tags = ()
        if backend == "plugin":
            spec = self._resolve_plugin_spec()
            if spec is not None:
                audio_tags = spec.audio_tags
        return build_english_mode_prompt(
            difficulty_block=difficulty_block,
            skip_mode=skip_mode,
            proactive=proactive,
            backend=backend,
            voice_with_text=bool(self._plugin_setting("voice_with_text", True)),
            correct_first=bool(self._plugin_setting("correct_first", True)),
            explicit_voice_off=(self._voice_backend_mode() == "off"),
            audio_tags=audio_tags,
        )

    def _reply_voice_hint(self, backend: str | None = None) -> str:
        if backend is None:
            backend = self._effective_voice_backend()
        return build_reply_voice_hint(
            backend,
            bool(self._plugin_setting("voice_with_text", True)),
            explicit_voice_off=(self._voice_backend_mode() == "off"),
        )

    def _replyer_english_prompt(self, stream_id: str = "", proactive: bool = False) -> str:
        score: float | None = None
        if stream_id:
            score = float(self._get_level_entry(stream_id)["score"])
        return build_replyer_english_prompt(
            score=score,
            proactive=proactive,
            correct_first=bool(self._plugin_setting("correct_first", True)),
        )

    @HookHandler("maisaka.planner.before_request", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def handle_planner_before_request(self, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._planner_before_request(kwargs)
        except Exception:
            LOGGER.exception("学英语 planner Hook 处理异常，已放弃改写")
            return {}

    def _planner_before_request(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(self._plugin_setting("enabled", True))
        stream_id = str(kwargs.get("session_id") or kwargs.get("stream_id") or "").strip()
        active = enabled and self._is_active(stream_id)
        modified: dict[str, Any] = {}

        items = kwargs.get("items")
        tool_definitions = kwargs.get("tool_definitions")
        reply_available = isinstance(tool_definitions, list) and any(
            _tool_name(definition) == "reply" for definition in tool_definitions
        )
        reply_has_voice = reply_has_attach_voice(tool_definitions) if reply_available else None
        if reply_has_voice is not None:
            # 宿主 reply 工具带 attach_voice，说明 MaiBot 模型设置里配置了内置语音合成。
            self._builtin_tts_hint = reply_has_voice
        backend = self._effective_voice_backend(reply_has_voice) if active else "off"
        skip_mode = active and self._skip_replyer(reply_has_voice)
        proactive_turn = active and is_proactive_turn(items)
        if active and not proactive_turn:
            self._mark_practice_day(stream_id)
        # 主动任务轮（MaiWeave 生活跟进 / 没话找话等）：MaiWeave 只认 reply 作为发言工具，
        # 且会把它白名单外的调用改写成 wait 或丢弃；因此本轮沿用 reply + Replyer 英语链路，
        # 不把 english_say 塞回去，避免发出去了但回执被记成「选择沉默」而重复触发。
        proactive_reply_mode = skip_mode and reply_available and proactive_turn
        say_available = isinstance(tool_definitions, list) and any(
            _tool_name(definition) == SAY_TOOL for definition in tool_definitions
        )
        direct_say_mode = bool(active and skip_mode and not proactive_reply_mode and say_available and stream_id)
        if direct_say_mode:
            now = time.time()
            self._direct_say_pending[stream_id] = now
            if len(self._direct_say_pending) > 32:
                self._direct_say_pending = {
                    key: value
                    for key, value in self._direct_say_pending.items()
                    if now - value <= 300
                }
        elif stream_id:
            self._direct_say_pending.pop(stream_id, None)
        if proactive_turn and stream_id:
            now = time.time()
            self._proactive_streams[stream_id] = now
            if len(self._proactive_streams) > 32:
                self._proactive_streams = {
                    key: value
                    for key, value in self._proactive_streams.items()
                    if now - value <= PROACTIVE_REPLY_TTL_SEC
                }
        elif stream_id:
            self._proactive_streams.pop(stream_id, None)
        if isinstance(items, list) and items:
            new_items: list[Any] = [dict(item) if isinstance(item, dict) else item for item in items]
            items_changed = False
            if skip_mode and not proactive_reply_mode:
                # 只清掉旧 reply 历史，保留历史 english_say 调用作为模型可模仿的正向示范。
                new_items, removed = prune_tool_history(new_items, ("reply",))
                if removed:
                    items_changed = True
                    LOGGER.info(
                        "英语模式已清理历史工具调用: %s",
                        ", ".join(f"{name}×{count}" for name, count in removed.items()),
                    )
                new_items, removed_searches = prune_reply_search_history(new_items)
                if removed_searches:
                    items_changed = True
                    LOGGER.info("英语模式已清理搜索 reply 的 tool_search 历史: %d 条", removed_searches)
                new_items, removed_assistant = prune_dead_assistant_history(new_items)
                if removed_assistant:
                    items_changed = True
                    LOGGER.info("英语模式已清理历史未发送纯文本输出: %d 条", removed_assistant)
                new_items, neutralized = _neutralize_reply_conflicts_in_items(new_items)
                if neutralized:
                    items_changed = True
                    LOGGER.info("英语模式已消除冲突的 reply 指令: %d 处", neutralized)
            elif proactive_reply_mode:
                # 主动任务轮提供的是 reply，剪掉历史 english_say 避免误调不存在的工具。
                new_items, removed = prune_tool_history(new_items, (SAY_TOOL,))
                if removed:
                    items_changed = True
                    LOGGER.info(
                        "英语模式主动任务轮已清理历史工具调用: %s",
                        ", ".join(f"{name}×{count}" for name, count in removed.items()),
                    )
            if active:
                sys_index = next(
                    (
                        index
                        for index, item in enumerate(new_items)
                        if isinstance(item, dict) and item.get("item_type") == "SystemMessageItem"
                    ),
                    None,
                )
                if sys_index is None:
                    LOGGER.warning("本轮上下文没有 SystemMessageItem，跳过英语模式提示注入")
                else:
                    sys_item = dict(new_items[sys_index])
                    parts = list(sys_item.get("parts") or [])
                    prompt = self._english_mode_prompt(
                        stream_id, proactive=proactive_turn, skip_mode=skip_mode, backend=backend
                    )
                    parts.append({"type": "text", "text": "\n\n" + prompt})
                    sys_item["parts"] = parts
                    new_items[sys_index] = sys_item
                    items_changed = True
            if items_changed:
                modified["items"] = new_items

        if isinstance(tool_definitions, list):
            reply_voice_hint = self._reply_voice_hint(backend) if active else ""
            hidden_mode_tool = (START_TOOL if active else STOP_TOOL) if enabled else None
            new_tools: list[Any] = []
            tools_changed = False
            for definition in tool_definitions:
                name = _tool_name(definition)
                if not enabled and name in (START_TOOL, STOP_TOOL, SAY_TOOL):
                    tools_changed = True
                    continue
                if name == hidden_mode_tool:
                    tools_changed = True
                    continue
                if name == SAY_TOOL:
                    if not skip_mode or proactive_reply_mode:
                        tools_changed = True
                        continue
                    if active and isinstance(definition, dict):
                        new_tools.append(_patch_say_tool(definition, bool(self._plugin_setting("correct_first", True))))
                        tools_changed = True
                        continue
                if name == "reply":
                    if skip_mode and not proactive_reply_mode:
                        tools_changed = True
                        continue
                    if active and isinstance(definition, dict):
                        new_tools.append(_patch_reply_tool(definition, reply_voice_hint))
                        tools_changed = True
                        continue
                new_tools.append(definition)
            if tools_changed:
                modified["tool_definitions"] = new_tools

        if not modified:
            return {}
        return {"modified_kwargs": {**kwargs, **modified}}

    @HookHandler("maisaka.planner.after_response", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def handle_planner_after_response(self, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._planner_after_response(kwargs)
        except Exception:
            LOGGER.exception("学英语 planner after_response Hook 处理异常，已放弃改写")
            return {}

    def _is_proactive_stream(self, stream_id: str) -> bool:
        marked_at = self._proactive_streams.get(stream_id, 0.0)
        return bool(marked_at and time.time() - marked_at <= PROACTIVE_REPLY_TTL_SEC)

    def _planner_after_response(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """英语模式下兜底处理 Planner 输出：直发模式转 english_say，Replyer 模式修正语音参数。"""
        stream_id = str(kwargs.get("session_id") or kwargs.get("stream_id") or "").strip()
        if not stream_id or not self._is_active(stream_id) or not bool(self._plugin_setting("enabled", True)):
            return {}
        raw_items = kwargs.get("output_items")
        if not isinstance(raw_items, list) or not raw_items:
            return {}

        marked_at = self._direct_say_pending.get(stream_id, 0.0)
        is_direct = bool(marked_at and time.time() - marked_at <= 300 and self._skip_replyer())
        if marked_at and not is_direct:
            self._direct_say_pending.pop(stream_id, None)

        if is_direct:
            if any(isinstance(item, dict) and item.get("item_type") == "FunctionCallItem" for item in raw_items):
                return {}
            text = assistant_text_from_output_items(raw_items)
            if not text:
                return {}
            self._direct_say_pending.pop(stream_id, None)
            if not _looks_like_deliverable_english(text):
                LOGGER.warning(
                    "英语模式 Planner 裸输出疑似内部推理或非英文文本，已放弃转为 english_say: stream=%s chars=%d",
                    stream_id, len(text),
                )
                return {}
            converted = _convert_plain_output_to_say_call(raw_items, text)
            LOGGER.warning(
                "英语模式 Planner 未调用工具，已将纯文本回复转为 english_say 发送: stream=%s chars=%d",
                stream_id, len(text),
            )
            return {"modified_kwargs": {**kwargs, "output_items": converted}}

        backend = self._effective_voice_backend()
        if backend in ("builtin", "plugin") or self._voice_backend_mode() == "off":
            patched, changed = patch_reply_call_voice_args(
                raw_items,
                backend=backend,
                voice_with_text=bool(self._plugin_setting("voice_with_text", True)),
                known_extensions=all_known_voice_reply_extensions(),
            )
            if changed:
                return {"modified_kwargs": {**kwargs, "output_items": patched}}
        return {}

    @HookHandler("maisaka.replyer.before_request", mode=HookMode.BLOCKING)
    async def handle_replyer_before_request(self, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._replyer_before_request(kwargs)
        except Exception:
            LOGGER.exception("学英语 replyer Hook 处理异常，已放弃改写")
            return {}

    def _replyer_before_request(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(self._plugin_setting("enabled", True))
        stream_id = str(kwargs.get("session_id") or kwargs.get("stream_id") or "").strip()
        if not (enabled and self._is_active(stream_id)):
            return {}
        proactive = self._is_proactive_stream(stream_id)
        if not self._skip_replyer() and not proactive:
            reply_tool_args = kwargs.get("reply_tool_args")
            difficulty = reply_tool_args.get("difficulty") if isinstance(reply_tool_args, dict) else None
            try:
                first_attempt = int(kwargs.get("attempt", 1)) <= 1
            except (TypeError, ValueError):
                first_attempt = True
            if first_attempt:
                self._apply_requested_difficulty(stream_id, difficulty)
        extra_prompt = str(kwargs.get("extra_prompt") or "").strip()
        english_prompt = self._replyer_english_prompt(stream_id, proactive=proactive)
        combined = f"{extra_prompt}\n\n{english_prompt}" if extra_prompt else english_prompt
        return {"modified_kwargs": {**kwargs, "extra_prompt": combined}}

    @staticmethod
    def _extract_reply_instruct(reply_tool_args: Any) -> str:
        if not isinstance(reply_tool_args, dict):
            return ""
        expr = reply_tool_args.get("expression_intent")
        if isinstance(expr, dict):
            tone = str(expr.get("tone") or "").strip()
            if tone:
                return tone[:500]
        return ""

    async def _deliver_reply_voice(
        self,
        *,
        stream_id: str,
        speech_text: str,
        group_id: str = "",
        instruct: str = "",
    ) -> None:
        """Replyer 模式下通过已适配的语音插件 API 自动补发英文语音（使用英语陪练的音色与语速）。"""
        if not self._api_catalog and self._voice_backend_mode() in ("auto", "plugin"):
            await self._refresh_voice_choices_once()
        spec = self._resolve_plugin_spec()
        if spec is None:
            return
        voice_value = str(self._plugin_setting("voice", FOLLOW_VOICE) or FOLLOW_VOICE).strip()
        voice_override = "" if voice_value == FOLLOW_VOICE else voice_value
        speed_value = self._plugin_setting("speed", 1.0)
        if isinstance(speed_value, bool) or not isinstance(speed_value, (int, float)):
            speed_value = 1.0
        try:
            api_result = await self._call_voice_api_with_speed_fallback(
                spec,
                stream_id=stream_id,
                text=speech_text,
                with_text=False,
                instruct=instruct,
                voice=voice_override,
                speed=float(speed_value),
                group_id=group_id,
            )
        except Exception as exc:
            LOGGER.warning("英语模式 Replyer 补发语音调用失败: stream=%s err=%s", stream_id, exc)
            return

        if isinstance(api_result, dict) and spec.kind == "send":
            ok, payload, parsed_error = normalize_result_payload(api_result)
            nested_failed = self._send_receipt_failed(payload)
            if not nested_failed and (payload.get("sent_voice") is True or ok is True):
                LOGGER.info("英语模式 Replyer 语音已发送: stream=%s", stream_id)
            else:
                LOGGER.warning(
                    "英语模式 Replyer 语音未确认发送: stream=%s err=%s",
                    stream_id, parsed_error or payload.get("error") or ("嵌套 send 回执失败" if nested_failed else ""),
                )
            return
        if isinstance(api_result, dict) and spec.kind == "synth":
            audio_base64, audio_error = await self._resolve_synth_audio(spec, api_result)
            if not audio_base64:
                LOGGER.warning("英语模式 Replyer 语音合成失败: stream=%s err=%s", stream_id, audio_error)
                return
            sent_voice, voice_error = await self._send_voice_audio(
                audio_base64,
                stream_id,
                display_text=speech_text,
                already_sent_text=True,
            )
            if sent_voice:
                LOGGER.info("英语模式 Replyer 语音已发送: stream=%s", stream_id)
            else:
                LOGGER.warning("英语模式 Replyer 语音发送失败: stream=%s err=%s", stream_id, voice_error)

    async def _run_reply_voice_job(self, job: dict[str, Any]) -> None:
        stream_id = str(job["stream_id"])
        try:
            event: asyncio.Event = job["event"]
            try:
                await asyncio.wait_for(event.wait(), timeout=10.0)
                await asyncio.sleep(0.2)
            except asyncio.TimeoutError:
                LOGGER.debug("英语模式 Replyer 补发语音等待文字送达确认超时，已放弃补发: stream=%s", stream_id)
                return
            if job.get("failed") or not job.get("confirmed") or self._pending_reply_voice.get(stream_id) is not job:
                return
            if not bool(self._plugin_setting("enabled", True)) or not self._is_active(stream_id):
                return
            speech_text = str(job.get("speech_text") or "").strip()
            if not speech_text:
                return
            await self._deliver_reply_voice(
                stream_id=stream_id,
                speech_text=speech_text,
                group_id=str(job.get("group_id") or ""),
                instruct=str(job.get("instruct") or ""),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("英语模式 Replyer 语音后台任务异常: stream=%s", stream_id)
        finally:
            if self._pending_reply_voice.get(stream_id) is job:
                self._pending_reply_voice.pop(stream_id, None)

    def _schedule_reply_voice(self, stream_id: str, speech_text: str, *, instruct: str = "") -> None:
        previous = self._pending_reply_voice.pop(stream_id, None)
        if previous is not None:
            previous["failed"] = True
            prev_task = previous.get("task")
            if isinstance(prev_task, asyncio.Task) and not prev_task.done():
                prev_task.cancel()
        job: dict[str, Any] = {
            "stream_id": stream_id,
            "speech_text": speech_text,
            "instruct": instruct,
            "expected_segments": 1,
            "sent_segments": 0,
            "group_id": "",
            "event": asyncio.Event(),
            "failed": False,
            "confirmed": False,
            "created_at": time.time(),
            "task": None,
        }
        self._pending_reply_voice[stream_id] = job
        task = asyncio.create_task(self._run_reply_voice_job(job))
        job["task"] = task
        self._reply_voice_tasks.add(task)
        task.add_done_callback(self._reply_voice_tasks.discard)

    @HookHandler("maisaka.reply.before_post_process", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def handle_reply_before_post_process(self, **kwargs: Any) -> dict[str, Any]:
        try:
            enabled = bool(self._plugin_setting("enabled", True))
            stream_id = str(kwargs.get("session_id") or kwargs.get("stream_id") or "").strip()
            if not (enabled and self._is_active(stream_id)):
                return {}
            response = str(kwargs.get("response") or "").strip()
            if response and not self._api_catalog and self._voice_backend_mode() in ("auto", "plugin"):
                await self._refresh_voice_choices_once()
            if response and self._effective_voice_backend() == "plugin":
                spec = self._resolve_plugin_spec()
                # 声明了 language 能力的语音插件（如多语种 TTS）要求语气指令与目标语言一致：
                # 纯英文语气正常透传，仅清空含中文的语气描述，避免带出中文腔或改变音色。
                instruct = self._sanitize_english_instruct(
                    spec, self._extract_reply_instruct(kwargs.get("reply_tool_args"))
                )
                self._schedule_reply_voice(stream_id, response, instruct=instruct)
            # 关闭中文断句器和中文错别字插件，避免英文句子被按中文标点/节奏切碎；
            # 保持 skip_post_process=False，把分段控制交给下方的 after_split。
            return {
                "modified_kwargs": {
                    **kwargs,
                    "enable_splitter": False,
                    "enable_chinese_typo": False,
                }
            }
        except Exception:
            LOGGER.exception("学英语 before_post_process Hook 处理异常，已放弃改写")
            return {}

    @HookHandler("maisaka.reply.after_split", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def handle_reply_after_split(self, **kwargs: Any) -> dict[str, Any]:
        try:
            enabled = bool(self._plugin_setting("enabled", True))
            stream_id = str(kwargs.get("session_id") or kwargs.get("stream_id") or "").strip()
            if not (enabled and self._is_active(stream_id)):
                return {}
            raw_segments = kwargs.get("segments")
            if not isinstance(raw_segments, list) or not raw_segments:
                return {}
            pieces = [
                str(seg.get("text") or "").strip()
                for seg in raw_segments
                if isinstance(seg, dict) and str(seg.get("text") or "").strip()
            ]
            if not pieces:
                return {}
            combined = "\n".join(pieces)
            lines = [line.strip() for line in combined.splitlines() if line.strip()]
            if not lines:
                return {}

            correct_first = bool(self._plugin_setting("correct_first", True))
            proactive = self._is_proactive_stream(stream_id)
            first_quote = bool(raw_segments[0].get("quote_previous", False)) if isinstance(raw_segments[0], dict) else False
            if len(lines) >= 2 and correct_first and not proactive:
                # 第一行纠错句单独成条并标记 is_correction=True，防止被主程序与正文合并；
                # 其余英文正文合并为完整一条，避免从句中切碎。
                new_segments = [
                    {"text": lines[0], "separator": "", "quote_previous": first_quote, "is_correction": True},
                    {"text": "\n".join(lines[1:]), "separator": "", "quote_previous": False, "is_correction": False},
                ]
            else:
                new_segments = [
                    {"text": "\n".join(lines), "separator": "", "quote_previous": first_quote, "is_correction": False},
                ]

            job = self._pending_reply_voice.get(stream_id)
            if job is not None:
                job["expected_segments"] = len(new_segments)
                job["speech_text"] = "\n".join(seg["text"] for seg in new_segments)
            spec = self._resolve_plugin_spec()
            if spec is not None and spec.audio_tags_strip:
                cleaned_segments: list[dict[str, Any]] = []
                for seg in new_segments:
                    raw_text = str(seg.get("text") or "")
                    stripped = strip_audio_tags(raw_text, spec.audio_tags_strip)
                    cleaned_segments.append({**seg, "text": stripped or raw_text})
                new_segments = cleaned_segments
            return {"modified_kwargs": {**kwargs, "segments": new_segments}}
        except Exception:
            LOGGER.exception("学英语 after_split Hook 处理异常，已放弃改写")
            return {}

    @staticmethod
    def _message_stream_and_group(message: Any) -> tuple[str, str, bool]:
        """从 send_service.after_send 的 message 中提取 (stream_id, group_id, is_voice)。"""
        if not isinstance(message, dict):
            return "", "", False
        msg_info = message.get("message_info") if isinstance(message.get("message_info"), dict) else {}
        chat_info = message.get("chat_info") if isinstance(message.get("chat_info"), dict) else {}
        group_info = msg_info.get("group_info") if isinstance(msg_info.get("group_info"), dict) else {}
        stream_id = str(
            message.get("session_id")
            or message.get("stream_id")
            or message.get("chat_id")
            or chat_info.get("stream_id")
            or msg_info.get("stream_id")
            or ""
        ).strip()
        group_id = str(group_info.get("group_id") or message.get("group_id") or "").strip()
        raw_segments = message.get("raw_message") or message.get("message_segments") or []
        is_voice = False
        if isinstance(raw_segments, list):
            is_voice = any(
                isinstance(seg, dict) and str(seg.get("type") or "").lower() in ("voice", "record", "audio")
                for seg in raw_segments
            )
        return stream_id, group_id, is_voice

    @HookHandler("send_service.after_send", mode=HookMode.OBSERVE, order=HookOrder.LATE)
    async def handle_after_send(self, message: Any = None, sent: bool = False, **kwargs: Any) -> None:
        if not self._pending_reply_voice:
            return
        stream_id, group_id, is_voice = self._message_stream_and_group(message)
        if not stream_id or is_voice:
            return
        job = self._pending_reply_voice.get(stream_id)
        if job is None:
            return
        if not sent:
            job["failed"] = True
            job["event"].set()
            return
        if group_id and not job.get("group_id"):
            job["group_id"] = group_id
        job["sent_segments"] = int(job.get("sent_segments") or 0) + 1
        if job["sent_segments"] >= int(job.get("expected_segments") or 1):
            job["confirmed"] = True
            job["event"].set()


def create_plugin() -> EnglishPracticePlugin:
    return EnglishPracticePlugin()
