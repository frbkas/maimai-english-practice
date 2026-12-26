"""英语陪练模式的提示词构造、工具定义改写与上下文历史剪枝。"""

from __future__ import annotations

import copy
import json
import re
import uuid
from datetime import datetime
from typing import Any

from .report import CJK_RE
from .state import DIFFICULTY_EARLY_TURNS, MAX_DIFFICULTY, MIN_DIFFICULTY

START_TOOL = "english_mode_start"
STOP_TOOL = "english_mode_stop"
SAY_TOOL = "english_say"
PROACTIVE_TASK_TAG = "<plugin_proactive_task"

REPLY_INSTRUCTION_SUBSTITUTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"如果说的话有情感表达，想发语音时调用\s*`?reply`?\s*并启用[^\n，。]{0,20}?语音扩展[^\n]*?。"),
        "如果说的话有情感表达，想发语音时由 english_say 按设置自动发送语音；"
        "在 instruct 填语气，text 只写要说的内容，不要自行填写 plugin_options 或 attach_voice。",
    ),
    (
        re.compile(r"调用\s*`?reply`?\s*前，把这轮已经确定的结论.*?把已确定的内容作为最终回复必须保留的要求。", re.S),
        "调用 `english_say` 前，把要直接发给对方的英文正文写进 `text`；"
        "不要把意图描述、分析理由或“告诉对方……”写进 `text`。需要提问时，直接把问题写进 `text`。",
    ),
    (
        re.compile(r"发送到聊天的回复必须通过\s*reply\s*工具[^\n]*?不然用户无法看见。"),
        "发送到聊天的回复必须通过 english_say 工具，当你判断现在应该对用户发出一条可见回复时调用 "
        "english_say。调用后会把 text 真正展示给用户。发言必须通过 english_say 工具，不然用户无法看见。",
    ),
    (
        re.compile(r"关注你之前\s*reply\s*后发送的内容"),
        "关注你之前 english_say 后发送的内容",
    ),
    (
        re.compile(r"用\s*reply\s*回复"),
        "用 english_say 发送英文回复",
    ),
    (
        re.compile(r"提供\s*reply\s*时用它发送[，,]\s*after_reply\s*=\s*stop为发送后结束。?"),
        "发送英文回复用 english_say（本轮没有 reply 工具）。",
    ),
)

INTERNAL_THOUGHT_RE = re.compile(
    r"(english_say|english_mode_start|english_mode_stop|reply_intent|tool_call|tool_search|"
    r"不需要回复|无需回复|暂不回复|保持沉默|我应该调用|应该调用|调用\s*`?(?:reply|wait|english_)|"
    r"^\[思考\]|^思考[:：]|^分析[:：]|"
    r"^(?:thought|reasoning|analysis|note|plan)\s*:|"
    r"^(?:i should|let me think|no reply needed|do not reply|stay silent)\b)",
    re.IGNORECASE,
)


def tool_name(definition: Any) -> str:
    if not isinstance(definition, dict):
        return ""
    function = definition.get("function")
    if isinstance(function, dict):
        return str(function.get("name") or "")
    return str(definition.get("name") or "")


def neutralize_reply_instructions(text: str) -> tuple[str, int]:
    """跳过 Replyer 时，把上下文里指向 reply 工具的指令改写为 english_say。"""
    total = 0
    for pattern, replacement in REPLY_INSTRUCTION_SUBSTITUTIONS:
        text, count = pattern.subn(replacement, text)
        total += count
    return text, total


def neutralize_reply_conflicts_in_items(items: list[Any]) -> tuple[list[Any], int]:
    """只改写系统消息与已知的框架/MaiWeave 指令块，不改动真实聊天消息。"""
    rewritten_items: list[Any] = []
    total = 0
    for item in items:
        if not isinstance(item, dict):
            rewritten_items.append(item)
            continue
        item_type = item.get("item_type")
        parts = item.get("parts")
        if not isinstance(parts, list):
            rewritten_items.append(item)
            continue
        part_texts = [
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        joined = "\n".join(part_texts).lstrip()
        is_system = item_type == "SystemMessageItem"
        is_injected_instruction = joined.startswith("请分析后决定下一步") or joined.startswith("【MaiWeave 当前生活】")
        if not (is_system or is_injected_instruction):
            rewritten_items.append(item)
            continue
        new_parts: list[Any] = []
        item_changed = False
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "text":
                original = str(part.get("text") or "")
                updated, count = neutralize_reply_instructions(original)
                if count:
                    part = dict(part)
                    part["text"] = updated
                    item_changed = True
                    total += count
            new_parts.append(part)
        if item_changed:
            item = dict(item)
            item["parts"] = new_parts
        rewritten_items.append(item)
    return rewritten_items, total


def looks_like_deliverable_english(text: str) -> bool:
    """判断模型裸输出的纯文本是否像真正要发给用户的英文，拦截中文内心独白或元指令。"""
    cleaned = str(text or "").strip()
    if not cleaned:
        return False
    if INTERNAL_THOUGHT_RE.search(cleaned):
        return False
    latin_chars = len(re.findall(r"[A-Za-z]", cleaned))
    cjk_chars = len(CJK_RE.findall(cleaned))
    if latin_chars == 0:
        return False
    # 中文占比过高时大概率是 Planner 内部推理或中文说明，不能直接裸发给用户。
    if cjk_chars > 0 and cjk_chars >= latin_chars:
        return False
    return True


def assistant_text_from_output_items(items: list[Any]) -> str:
    """提取模型直接输出的纯文本正文（无工具调用时可作为兜底回复）。"""
    texts: list[str] = []
    for item in items:
        if not isinstance(item, dict) or item.get("item_type") != "AssistantMessageItem":
            continue
        for part in item.get("parts") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                text = str(part.get("text") or "").strip()
                if text:
                    texts.append(text)
    return "\n\n".join(texts).strip()


def convert_plain_output_to_say_call(items: list[Any], text: str) -> list[Any]:
    """把 Planner 的纯文本输出替换为一次 english_say 调用，避免回复被静默丢弃。"""
    turn_id = ""
    timestamp = datetime.now().isoformat()
    for item in items:
        if not isinstance(item, dict) or item.get("item_type") != "AssistantMessageItem":
            continue
        meta = item.get("meta")
        if not isinstance(meta, dict):
            continue
        turn_id = str(meta.get("logical_turn_id") or "").strip()
        if meta.get("timestamp"):
            timestamp = str(meta["timestamp"])
        if turn_id:
            break
    if not turn_id:
        turn_id = uuid.uuid4().hex
    call_item = {
        "item_type": "FunctionCallItem",
        "meta": {
            "item_id": uuid.uuid4().hex,
            "logical_turn_id": turn_id,
            "timestamp": timestamp,
        },
        "tool_call": {
            "call_id": "call_say_fallback_" + uuid.uuid4().hex,
            "func_name": SAY_TOOL,
            "args": {"text": text, "instruct": ""},
            "extra_content": {
                "tool_call_source": "plugin_fallback",
                "tool_call_source_label": "英语直发兜底",
            },
        },
    }
    converted: list[Any] = []
    inserted = False
    for item in items:
        if isinstance(item, dict) and item.get("item_type") == "AssistantMessageItem":
            if not inserted:
                converted.append(call_item)
                inserted = True
            continue
        converted.append(item)
    if not inserted:
        converted.append(call_item)
    return converted


def patch_reply_tool(definition: dict[str, Any], voice_hint: str) -> dict[str, Any]:
    """在 reply 工具定义上追加英语模式语音要求与难度字段（不改变原有参数语义）。"""
    copied = copy.deepcopy(definition)
    target = copied.get("function") if isinstance(copied.get("function"), dict) else copied
    description = str(target.get("description") or "")
    difficulty_rule = (
        "难度判断（必须结合对方对话动态执行）：根据对方最新英文以及最近几轮对话中的句长、句式、"
        "词汇、语法准确度和理解衔接情况，判断本轮回复应使用的难度，并写入 difficulty（1–10，可带小数）。"
        "回复正文与纠错句都不要超过该难度；不确定或对方只回 ok/yes/表情/过短内容时 difficulty 留空，沿用当前难度。"
    )
    for extra in (voice_hint, difficulty_rule):
        if extra and extra not in description:
            description = f"{description}\n{extra}".strip()
    target["description"] = description
    parameters = target.get("parameters")
    if isinstance(parameters, dict):
        properties = parameters.get("properties")
        if isinstance(properties, dict):
            if isinstance(properties.get("plugin_options"), dict):
                option = properties["plugin_options"]
                option_description = str(option.get("description") or "")
                if voice_hint and voice_hint not in option_description:
                    option["description"] = f"{option_description} {voice_hint}".strip()
            expr_intent = properties.get("expression_intent")
            if isinstance(expr_intent, dict):
                expr_props = expr_intent.get("properties")
                if isinstance(expr_props, dict) and isinstance(expr_props.get("tone"), dict):
                    tone_field = expr_props["tone"]
                    tone_desc = str(tone_field.get("description") or "")
                    tone_rule = "英语模式下请用简短英文描述轻度语气或节奏（如 warm and relaxed），不要描述年龄、口音或音色。"
                    if tone_rule not in tone_desc:
                        tone_field["description"] = f"{tone_desc} {tone_rule}".strip()
            difficulty_field = properties.get("difficulty")
            if not isinstance(difficulty_field, dict):
                properties["difficulty"] = {
                    "type": "number",
                    "description": "可选：根据对方对话动态判断的本轮回复难度，1–10 连续分值，可带小数；1 最简单，10 最难，当前默认 4.0。无法判断或对方回复过短时留空，沿用当前难度。",
                    "minimum": 1,
                    "maximum": 10,
                }
            else:
                difficulty_field["type"] = "number"
                difficulty_field["minimum"] = 1
                difficulty_field["maximum"] = 10
                field_description = str(difficulty_field.get("description") or "")
                if "根据对方对话动态判断" not in field_description:
                    difficulty_field["description"] = (
                        f"{field_description} 根据对方对话动态判断的本轮回复难度（1–10，可带小数）；"
                        "无法判断或回复过短时留空，沿用当前难度。"
                    ).strip()
    return copied


def patch_say_tool(definition: dict[str, Any], correct_first: bool) -> dict[str, Any]:
    """按当前纠错开关调整 english_say 工具定义，避免重复拼接已有静态说明。"""
    copied = copy.deepcopy(definition)
    target = copied.get("function") if isinstance(copied.get("function"), dict) else copied
    parameters = target.get("parameters")
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    if not correct_first:
        if isinstance(properties, dict):
            properties.pop("correction", None)
        required = parameters.get("required") if isinstance(parameters, dict) else None
        if isinstance(required, list) and "correction" in required:
            parameters["required"] = [item for item in required if item != "correction"]
        return copied
    description = str(target.get("description") or "")
    if "correction" not in description:
        rule = (
            "纠错规则：对方最新英文有语法、用词或拼写错误时，把正确英文句子单独填进 correction，"
            "text 只写正常英文回应；没有错误留空。"
        )
        target["description"] = f"{description}\n{rule}".strip()
    return copied


def reply_has_attach_voice(tool_definitions: Any) -> bool | None:
    """检测宿主提供的 reply 工具是否带内置语音合成参数 attach_voice。"""
    if not isinstance(tool_definitions, list):
        return None
    for definition in tool_definitions:
        if tool_name(definition) != "reply" or not isinstance(definition, dict):
            continue
        function = definition.get("function")
        schema = function.get("parameters") if isinstance(function, dict) else definition.get("parameters")
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict):
            return False
        attach = properties.get("attach_voice")
        if not isinstance(attach, dict):
            return False
        enum = attach.get("enum")
        if isinstance(enum, list) and enum:
            return any(str(value) in ("voice_only", "with_text") for value in enum)
        return True
    return None


def patch_reply_call_voice_args(
    raw_items: list[Any],
    *,
    backend: str,
    voice_with_text: bool,
    known_extension: str = "",
    known_extensions: tuple[str, ...] | list[str] | set[str] = (),
) -> tuple[list[Any], bool]:
    """在走 Replyer 的 reply 工具调用里兜底修正语音参数，防止内置语音漏发或插件语音双发。"""
    ext_names: set[str] = {str(ext).strip() for ext in known_extensions if str(ext).strip()}
    if known_extension and str(known_extension).strip():
        ext_names.add(str(known_extension).strip())
    changed = False
    patched_items: list[Any] = []
    for item in raw_items:
        if not isinstance(item, dict) or item.get("item_type") != "FunctionCallItem":
            patched_items.append(item)
            continue
        call = item.get("tool_call")
        if not isinstance(call, dict):
            patched_items.append(item)
            continue
        name = str(call.get("func_name") or call.get("name") or "")
        if name != "reply":
            patched_items.append(item)
            continue
        raw_args = call.get("args")
        was_str = isinstance(raw_args, str)
        if was_str:
            try:
                args = json.loads(raw_args)
            except Exception:
                patched_items.append(item)
                continue
        elif isinstance(raw_args, dict):
            args = copy.deepcopy(raw_args)
        else:
            patched_items.append(item)
            continue
        if not isinstance(args, dict):
            patched_items.append(item)
            continue

        item_changed = False
        if backend == "builtin":
            desired = "with_text" if voice_with_text else "voice_only"
            if args.get("attach_voice") != desired:
                args["attach_voice"] = desired
                item_changed = True
            opts = args.get("plugin_options")
            if ext_names and isinstance(opts, dict):
                for ext in ext_names:
                    if ext in opts:
                        opts.pop(ext, None)
                        item_changed = True
        elif backend in ("plugin", "off"):
            if "attach_voice" in args and args.get("attach_voice"):
                args.pop("attach_voice", None)
                item_changed = True
            opts = args.get("plugin_options")
            if ext_names and isinstance(opts, dict):
                for ext in ext_names:
                    if ext in opts:
                        opts.pop(ext, None)
                        item_changed = True

        if item_changed:
            new_call = dict(call)
            new_call["args"] = json.dumps(args, ensure_ascii=False) if was_str else args
            new_item = dict(item)
            new_item["tool_call"] = new_call
            patched_items.append(new_item)
            changed = True
        else:
            patched_items.append(item)
    return (patched_items if changed else raw_items), changed


def prune_tool_history(items: list[Any], names: tuple[str, ...]) -> tuple[list[Any], dict[str, int]]:
    """成对剔除历史里指定工具的 FunctionCallItem 与 FunctionCallOutputItem。"""
    targets = set(names)
    drop: set[int] = set()
    target_call_ids: set[str] = set()
    removed: dict[str, int] = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("item_type") != "FunctionCallItem":
            continue
        call = item.get("tool_call")
        if not isinstance(call, dict):
            continue
        name = str(call.get("func_name") or call.get("name") or "")
        if name not in targets:
            continue
        drop.add(idx)
        removed[name] = removed.get(name, 0) + 1
        call_id = str(call.get("call_id") or call.get("id") or "")
        if call_id:
            target_call_ids.add(call_id)
    for idx, item in enumerate(items):
        if idx in drop or not isinstance(item, dict):
            continue
        if item.get("item_type") != "FunctionCallOutputItem":
            continue
        name = str(item.get("tool_name") or "")
        call_id = str(item.get("call_id") or "")
        if name in targets or (call_id and call_id in target_call_ids):
            drop.add(idx)
    if not drop:
        return items, {}
    return [item for idx, item in enumerate(items) if idx not in drop], removed


def prune_reply_search_history(items: list[Any]) -> tuple[list[Any], int]:
    """清理历史里搜索 reply 工具的 tool_search 调用及结果，避免模型模仿失败尝试。"""
    drop: set[int] = set()
    target_call_ids: set[str] = set()
    removed = 0
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("item_type") != "FunctionCallItem":
            continue
        call = item.get("tool_call")
        if not isinstance(call, dict):
            continue
        name = str(call.get("func_name") or call.get("name") or "")
        if name != "tool_search":
            continue
        args = call.get("args")
        try:
            blob = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        except Exception:
            blob = str(args)
        if "reply" not in blob.lower():
            continue
        drop.add(idx)
        removed += 1
        call_id = str(call.get("call_id") or call.get("id") or "")
        if call_id:
            target_call_ids.add(call_id)
    for idx, item in enumerate(items):
        if idx in drop or not isinstance(item, dict):
            continue
        if item.get("item_type") != "FunctionCallOutputItem":
            continue
        call_id = str(item.get("call_id") or "")
        if call_id and call_id in target_call_ids:
            drop.add(idx)
    if not drop:
        return items, 0
    return [item for idx, item in enumerate(items) if idx not in drop], removed


def prune_dead_assistant_history(items: list[Any]) -> tuple[list[Any], int]:
    """移除历史里未通过工具发送、被误存为助手回复的纯文本输出。"""
    kept: list[Any] = []
    removed = 0
    for item in items:
        if isinstance(item, dict) and item.get("item_type") == "AssistantMessageItem":
            removed += 1
            continue
        kept.append(item)
    return kept, removed


def is_proactive_turn(items: Any) -> bool:
    """按「最近一条真实触发消息」判断本轮是否为插件主动任务。

    上下文里会保留历史主动任务的 <plugin_proactive_task> 标签；只有最新一条
    非自己发出的消息/触发项就是主动任务时才算主动任务轮，用户的新消息或
    自己刚发出的回复都会让后续轮次回到普通对话。
    """
    if not isinstance(items, list):
        return False
    last_kind = ""
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("item_type")
        if item_type not in (None, "UserMessageItem"):
            continue
        texts: list[str] = []
        for part in item.get("parts") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                texts.append(str(part.get("text") or ""))
        if not texts and item.get("text"):
            texts.append(str(item.get("text")))
        joined = "\n".join(texts)
        if PROACTIVE_TASK_TAG in joined:
            last_kind = "proactive"
            continue
        if "<message " not in joined:
            continue
        if 'is_self_message="true"' in joined:
            last_kind = "self"
            continue
        last_kind = "user"
    return last_kind == "proactive"


def build_difficulty_prompt_block(
    *, score: float, turns: int, step: float, report_summary: str = ""
) -> str:
    lower = round(max(MIN_DIFFICULTY, score - step), 1)
    upper = round(min(MAX_DIFFICULTY, score + step), 1)
    stage = "冷启动校准期（前两轮判断）" if turns < DIFFICULTY_EARLY_TURNS else "常规调整期"
    block = (
        f"- 当前会话英语难度：{score:.1f}/10（1 = 基础短句，4 = 简短自然口语，5–7 = 日常到进阶，8–10 = 接近母语）。"
        f"当前是{stage}，本轮最多调整 ±{step:.1f} 分，允许范围 {lower:.1f}–{upper:.1f} 分。\n"
        "- 难度判断（必须结合对方对话动态执行，不要按固定档位或等级标签机械跳档）：每轮结合对方最新英文和最近几轮内容，"
        "观察句长、句式复杂度、词汇范围、语法准确度、理解与衔接情况，判断对方当前水平并决定本轮回复难度，"
        "把本轮目标难度填进 difficulty 参数。正文的语气、句式和词汇要与该难度一致；纠错句不要超过该难度。\n"
        "- 难度随对话自然小步浮动：对方表达流畅、理解准确时逐步调高；明显吃力、理解偏差或表达变短时调低；"
        "无法判断、对方只回 ok/yes/表情或内容过短时 difficulty 留空，沿用当前难度，不要为了调分而调分。"
    )
    if report_summary:
        block += (
            "\n- 近期英语水平观察（仅供你内部把握回复难度与纠错重点，自然融入对话即可，"
            f"不要主动向对方复述或像老师一样点评这份观察）：{report_summary}"
        )
    return block


def build_english_mode_prompt(
    *,
    difficulty_block: str,
    skip_mode: bool,
    proactive: bool,
    backend: str,
    voice_with_text: bool,
    correct_first: bool,
    explicit_voice_off: bool = False,
    audio_tags: tuple[str, ...] = (),
) -> str:
    tag_hint_line = (
        f"- 声音事件（可选）：需要笑声、叹气等自然停顿或反应时，可直接把 {', '.join(audio_tags)} "
        "写在英文正文对应位置，不要写进语气参数，也不要自造列表之外的标签。"
        if backend == "plugin" and audio_tags
        else ""
    )
    if skip_mode:
        if proactive:
            lines = [
                "【英语陪练模式】",
                "- 现在处于英语陪练模式：全程用自然、简短的英文和对方交流。",
                (
                    "- 本轮是插件发起的主动任务（没有新的用户消息）：直接用 reply 工具用英文开口。"
                    "把想主动说的话用英文写进 reply_intent（要点），chat_anlyze 照常概括当前对话局面，"
                    "reply_style 选「简短表达」或「正常回复」。任务里提到的 reply / chat_anlyze / reply_style "
                    f"都按本工具正常填写；本轮不提供 {SAY_TOOL}，不要尝试调用它。"
                ),
                "- 主动任务不需要检查或纠正对方之前的英文，也不要输出纠错句，直接表达本轮想主动说的事。",
            ]
            if backend == "plugin":
                lines.append(
                    "- 语音要求：本轮文字发出后由英语陪练插件自动按当前音色与语速补发语音；"
                    "调用 reply 时不要填写内置 attach_voice，也不要选择 plugin_options 里的语音扩展。"
                )
                lines.append(
                    "- 语气要求：每次发语音都根据回复内容在 expression_intent.tone 里用简短英文描述轻度语气或节奏"
                    "（如 warm and relaxed）；不要描述年龄、口音、音色或强表演动作，只有纯客观播报才留空。"
                )
                if tag_hint_line:
                    lines.append(tag_hint_line)
            else:
                lines.append("- 语音要求：本轮没有可用的语音发送方式，只发文字回复。")
            return "\n".join(lines)
        lines = [
            "【英语陪练模式】",
            "- 现在处于英语陪练模式：全程用自然、简短的英文和对方交流。",
            (
                f"- 当前已跳过 Replyer：所有可见回复都只由 {SAY_TOOL} 工具发送。把要发给对方的英文内容完整写进 text 参数；"
                "对方最新英文有错时，另外把正确句子填进 correction，不要把纠错句写进 text。"
                "reply 在本轮不可用，也不要调用 reply 或去 tool_search 搜索它。"
            ),
            (
                "- 用户要求解释句子、词义或用法时，直接在 text 里用英文把解释写完整并发出去，"
                "不要把解释当普通正文裸输出；也不要把 text 写成中文或“告诉对方……”这类第三人称意图描述。"
            ),
            difficulty_block,
        ]
        if backend == "plugin":
            if voice_with_text:
                with_text = (
                    "先发文字，再发语音；有纠错时纠正句和正文分别作为两条文字先发出，"
                    "再把两者合成一条语音一起朗读"
                )
            else:
                with_text = (
                    "正常只发语音；有纠错时先单独发一条纠正句文字，"
                    "语音仍把纠正句和正文合成一条一起朗读"
                )
            lines.append(
                f"- 语音要求：{SAY_TOOL} 会按设置发送语音（当前：{with_text}）；"
                "你只需要填好 correction、text 和 instruct，不要自行选择语音扩展或 attach_voice。"
            )
            lines.append(
                "- 语气要求：每次发语音都根据 text 的内容与情绪，在 instruct 里用简短英文描述轻度情绪或节奏"
                "（如 warm and relaxed、gentle, lightly teasing）；"
                "不要描述年龄、口音、音色或强表演动作，描述要随对话变化，只有纯客观播报才留空。"
            )
            if tag_hint_line:
                lines.append(tag_hint_line)
        else:
            lines.append(
                f"- 语音要求：{SAY_TOOL} 只发送文字，不发语音；有错时纠正句和正文仍分两条发送。"
            )
        if correct_first:
            lines.append(
                "- 纠错要求（字段分工，必须执行）：每轮先检查对方最新一句英文的语法、用词、单复数和词序；"
                "有错误时，把正确英文句子单独填进 correction 参数，text 只写正常英语回应；"
                "不要把纠错句写进 text，correction 不要加“Corrected:”等前缀或语法解释；"
                "没有错误就把 correction 留空，不要复述对方原句。"
            )
        lines.append(
            "- 退出：当对方明确表示不想继续练英语、要结束或恢复正常聊天时，调用 "
            f"{STOP_TOOL} 工具退出；如果只是聊新话题，继续用英文陪练，不要退出。"
        )
        return "\n".join(lines)
    if proactive:
        lines = [
            "【英语陪练模式】",
            "- 现在处于英语陪练模式：全程用自然、简短的英文和对方交流。",
            "- 本轮是插件发起的主动任务（没有新的用户消息）：照常通过 reply 工具用英文开口。",
            "- 主动任务不需要检查或纠正对方之前的英文，也不要输出纠错句，直接表达本轮想主动说的事。",
        ]
        if backend == "builtin":
            voice_mode = "with_text" if voice_with_text else "voice_only"
            lines.append(
                f'- 语音要求：调用 reply 时请设置 attach_voice 为 "{voice_mode}"'
                f'（{"先发文字，再发语音" if voice_with_text else "只发语音，不发文字"}）；'
                "不要填写 plugin_options 里的语音扩展。"
            )
        elif backend == "plugin":
            lines.append(
                "- 语音要求：本轮文字发出后由英语陪练插件自动按当前音色与语速补发语音；"
                "调用 reply 时不要填写内置 attach_voice，也不要选择 plugin_options 里的语音扩展。"
            )
            lines.append(
                "- 语气要求：expression_intent.tone 请用简短英文描述轻度语气或节奏（如 warm and relaxed）；"
                "不要描述年龄、口音、音色或强表演动作，只有纯客观播报才留空。"
            )
            if tag_hint_line:
                lines.append(tag_hint_line)
        elif explicit_voice_off:
            lines.append("- 语音要求：当前已关闭语音，本轮只发文字回复，不要填写 attach_voice 或语音扩展。")
        else:
            lines.append("- 语音要求：若当前提供了语音扩展（plugin_options），可按平时习惯自行决定是否启用；否则只发文字回复。")
        return "\n".join(lines)
    lines = [
        "【英语陪练模式】",
        "- 现在处于英语陪练模式：全程用自然、简短的英文和对方交流，照常通过 reply 工具发送回复。",
        "- 意图要求：调用 reply 时，expression_intent.focus 也用英文描述，不要把准备回复的正文写成中文。",
        difficulty_block,
    ]
    if backend == "builtin":
        voice_mode = "with_text" if voice_with_text else "voice_only"
        lines.append(
            f'- 语音要求：调用 reply 时请设置 attach_voice 为 "{voice_mode}"'
            f'（{"先发文字，再发语音" if voice_with_text else "只发语音，不发文字"}）；'
            "不要填写 plugin_options 里的语音扩展。"
        )
    elif backend == "plugin":
        lines.append(
            "- 语音要求：本轮文字发出后由英语陪练插件自动按当前音色与语速补发语音；"
            "调用 reply 时不要填写内置 attach_voice，也不要选择 plugin_options 里的语音扩展。"
        )
        lines.append(
            "- 语气要求：expression_intent.tone 也请用简短英文描述轻度语气或节奏（如 warm and relaxed）；"
            "不要描述年龄、口音、音色或强表演动作，只有纯客观播报才留空。"
        )
        if tag_hint_line:
            lines.append(tag_hint_line)
    else:
        if explicit_voice_off:
            lines.append("- 语音要求：当前已关闭语音，本轮只发文字回复，不要填写 attach_voice 或语音扩展。")
        else:
            lines.append("- 语音要求：若当前提供了语音扩展（plugin_options），可按平时习惯自行决定是否启用；否则只发文字回复。")
    if correct_first:
        lines.append(
            "- 纠错要求：如果对方这句英文有语法、用词或拼写错误，先在回复第一行单独给出正确的英文句子，"
            "然后换行继续正常英语对话；如果对方没有错误，就直接对话，不要每句都纠正，也不要复述对方原句。"
        )
    lines.append(
        "- 退出：当对方明确表示不想继续练英语、要结束或恢复正常聊天时，调用 "
        f"{STOP_TOOL} 工具退出；如果只是聊新话题，继续用英文陪练，不要退出。"
    )
    return "\n".join(lines)


def build_reply_voice_hint(backend: str, voice_with_text: bool, *, explicit_voice_off: bool = False) -> str:
    if backend == "builtin":
        voice_mode = "with_text" if voice_with_text else "voice_only"
        return (
            f'英语陪练模式：调用本工具时请设置 attach_voice 为 "{voice_mode}"；'
            "不要填写 plugin_options 里的语音扩展。"
        )
    if backend == "plugin":
        return (
            "英语陪练模式：语音由英语陪练插件自动按配置发送；"
            "调用本工具时不要填写 attach_voice，也不要选择 plugin_options 里的语音扩展。"
        )
    if explicit_voice_off:
        return "英语陪练模式：当前已关闭语音，请只发文字，不要填写 attach_voice 或语音扩展。"
    return ""


def build_replyer_english_prompt(*, score: float | None, proactive: bool, correct_first: bool) -> str:
    if proactive:
        lines = [
            "【英语陪练模式】",
            "- 本轮是插件发起的主动任务：直接用自然、简短的英文说出 Planner 指定的内容，"
            "不要写成中文或“告诉对方……”这类意图描述。",
            "- 主动任务不需要纠错：即使对方之前说过英文，也不要输出纠正句或“Corrected:”前缀，只输出本轮要主动说的英文。",
        ]
        if score is not None:
            lines.append(
                f"- 当前会话英语难度：{float(score):.1f}/10（1 = 基础短句，4 = 简短自然口语，"
                "5–7 = 日常到进阶，8–10 = 接近母语）。正文的句长、词汇和句式要与该难度一致。"
            )
        return "\n".join(lines)
    lines = [
        "【英语陪练模式】",
        "- 最终输出必须是自然、简短的英文，不要用中文续写；即使 Planner 的意图用中文描述，也要用英文表达同样内容。",
    ]
    if score is not None:
        lines.append(
            f"- 当前会话英语难度：{float(score):.1f}/10（1 = 基础短句，4 = 简短自然口语，"
            "5–7 = 日常到进阶，8–10 = 接近母语）。正文的句长、词汇和句式要与该难度一致；纠错句不要超过该难度。"
        )
    if correct_first:
        lines.append(
            "- 如果用户这句英文有语法、用词或拼写错误，第一行先单独给出正确的英文句子，"
            "再换行继续英文对话；没有错误就直接用单行英文回复，不要换行分段，不要复述对方原句。"
        )
    return "\n".join(lines)
