"""英语水平分析报告的数据整理、提示词构造与输出解析。"""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, Mapping

from .state import MAX_DIFFICULTY, MIN_DIFFICULTY, clamp_difficulty

REPORT_FILE_NAME = "english_level_report.json"
REPORT_WINDOW_SEC = 24 * 60 * 60
REPORT_WINDOWS: tuple[tuple[int, str], ...] = (
    (24 * 60 * 60, "近 24 小时"),
    (3 * 24 * 60 * 60, "近 3 天"),
    (7 * 24 * 60 * 60, "近 7 天"),
)
REPORT_PROMPT_TTL_SEC = 14 * 24 * 60 * 60
REPORT_AUTO_COOLDOWN_SEC = 5 * 60
REPORT_MAX_MESSAGES = 200
REPORT_MAX_CHARS = 8000
REPORT_MIN_MESSAGES = 3
REPORT_MIN_WORDS = 30
REPORT_SCORE_LINE_RE = re.compile(
    r"^\s*[#>*_\-\s]*(?:水平评分|综合评分|英语水平|评分|score)\s*[:：]\s*[*_`]*\s*([0-9]+(?:\.[0-9]+)?)(?:\s*/\s*10)?(?:\s*分)?[*_`\s]*$",
    re.IGNORECASE,
)
URL_RE = re.compile(r"(?:https?://\S+|www\.\S+)", re.IGNORECASE)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
EN_WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")


def normalize_report_entry(raw: Any, fallback_stream_id: str = "") -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    report_text = str(raw.get("report") or "").strip()
    if not report_text:
        return None
    try:
        generated_at = float(raw.get("generated_at") or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(generated_at) or generated_at <= 0:
        return None
    raw_count = raw.get("english_message_count", raw.get("message_count", 0))
    raw_words = raw.get("english_word_count", 0)
    try:
        message_count = max(0, int(raw_count or 0))
    except (TypeError, ValueError):
        message_count = 0
    try:
        word_count = max(0, int(raw_words or 0))
    except (TypeError, ValueError):
        word_count = 0
    window_label = str(raw.get("window_label") or "").strip() or "近 24 小时"
    raw_score = raw.get("suggested_score")
    suggested_score: float | None = None
    if raw_score is not None and not isinstance(raw_score, bool):
        try:
            val = float(raw_score)
            if math.isfinite(val):
                suggested_score = round(min(MAX_DIFFICULTY, max(MIN_DIFFICULTY, val)), 1)
        except (TypeError, ValueError):
            suggested_score = None
    return {
        "generated_at": generated_at,
        "window_start": float(raw.get("window_start") or 0),
        "window_end": float(raw.get("window_end") or 0),
        "window_label": window_label,
        "stream_id": str(raw.get("stream_id") or fallback_stream_id or "").strip(),
        "english_message_count": message_count,
        "english_word_count": word_count,
        "sample_limited": bool(raw.get("sample_limited")),
        "suggested_score": suggested_score,
        "sample_fingerprint": str(raw.get("sample_fingerprint") or "").strip(),
        "report": report_text[:1600],
    }


def extract_plain_text(message: dict[str, Any]) -> str:
    text = message.get("processed_plain_text")
    if isinstance(text, str) and text.strip():
        return " ".join(text.split())
    raw = message.get("raw_message")
    if isinstance(raw, dict) and isinstance(raw.get("message"), list):
        raw = raw["message"]
    if isinstance(raw, list):
        pieces: list[str] = []
        for component in raw:
            if isinstance(component, dict) and component.get("type") == "text":
                data = component.get("data")
                if isinstance(data, str) and data.strip():
                    pieces.append(data)
        return " ".join(" ".join(pieces).split())
    return ""


def message_timestamp(message: dict[str, Any]) -> float | None:
    try:
        timestamp = float(message.get("timestamp"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    return timestamp


def is_english_practice_message(text: str) -> tuple[bool, int]:
    """过滤 URL 与零星英文缩写，返回 (是否计入英文练习消息, 英文单词数)。"""
    stripped = URL_RE.sub(" ", text).strip()
    if not stripped:
        return False, 0
    words = EN_WORD_RE.findall(stripped)
    word_count = len(words)
    if word_count <= 0:
        return False, 0
    latin_chars = sum(len(word) for word in words)
    cjk_chars = len(CJK_RE.findall(stripped))
    total_alpha = latin_chars + cjk_chars
    if word_count >= 2 and (total_alpha == 0 or latin_chars / total_alpha >= 0.35):
        return True, word_count
    # 单词回复只在基本为纯英文且非极短口头缩写（如 OK / QQ）时计入。
    if cjk_chars == 0 and latin_chars >= 4:
        return True, word_count
    return False, 0


def collect_english_messages(
    raw_messages: list[Any], start_ts: float, end_ts: float
) -> dict[str, Any]:
    extracted: list[dict[str, Any]] = []
    for message in raw_messages:
        if not isinstance(message, dict):
            continue
        if bool(message.get("is_command")):
            continue
        info = message.get("message_info") if isinstance(message.get("message_info"), dict) else {}
        user = info.get("user_info") if isinstance(info.get("user_info"), dict) else {}
        if bool(user.get("is_bot")) or bool(message.get("is_mai")):
            continue
        text = extract_plain_text(message)
        if not text:
            continue
        is_english, msg_words = is_english_practice_message(text)
        if not is_english:
            continue
        timestamp = message_timestamp(message)
        if timestamp is not None and (timestamp < start_ts - 1 or timestamp > end_ts + 1):
            continue
        speaker_key = str(user.get("user_id") or message.get("user_id") or "").strip()
        extracted.append({"text": text, "timestamp": timestamp, "words": msg_words, "speaker": speaker_key})
    extracted.sort(key=lambda item: item["timestamp"] if item["timestamp"] is not None else 0.0)
    word_count = sum(int(item["words"]) for item in extracted)
    distinct_speakers: list[str] = []
    for item in extracted:
        key = item["speaker"]
        if key and key not in distinct_speakers:
            distinct_speakers.append(key)
    multi_speaker = len(distinct_speakers) > 1
    speaker_labels = {
        key: f"用户{chr(65 + idx)}" if idx < 26 else f"用户{idx + 1}"
        for idx, key in enumerate(distinct_speakers)
    }
    distinct_dates = {
        datetime.fromtimestamp(item["timestamp"]).date()
        for item in extracted
        if item["timestamp"] is not None
    }
    multi_day = (end_ts - start_ts) > 26 * 3600 or len(distinct_dates) > 1
    stamp_fmt = "%m-%d %H:%M" if multi_day else "%H:%M"
    selected = extracted[-REPORT_MAX_MESSAGES:]
    lines: list[str] = []
    total_chars = 0
    for item in reversed(selected):
        timestamp = item["timestamp"]
        stamp = datetime.fromtimestamp(timestamp).strftime(stamp_fmt) if timestamp else ""
        speaker = speaker_labels.get(item["speaker"], "用户") if multi_speaker else "用户"
        line = f"[{stamp}] {speaker}: {item['text']}" if stamp else f"{speaker}: {item['text']}"
        if len(line) > 1000:
            line = line[:1000] + "…"
        if total_chars + len(line) + 1 > REPORT_MAX_CHARS:
            break
        lines.append(line)
        total_chars += len(line) + 1
    lines.reverse()
    return {"lines": lines, "message_count": len(extracted), "word_count": word_count}


def build_report_prompt(
    collected: dict[str, Any],
    start_ts: float,
    end_ts: float,
    sample_limited: bool,
    window_label: str = "近 24 小时",
) -> list[dict[str, str]]:
    start_str = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d %H:%M")
    end_str = datetime.fromtimestamp(end_ts).strftime("%Y-%m-%d %H:%M")
    system_prompt = (
        f"你是一个英语学习分析助手。请根据提供的用户在{window_label}内的英文消息，给出综合英语水平评分和一段简体中文观察。\n"
        "输出格式：\n"
        "第一行必须单独写：水平评分: X.X（1.0–10.0 的一位小数；1 = 基础短句，4 = 简短自然口语，5–7 = 日常到进阶，8–10 = 接近母语）\n"
        "第二行起写简体中文的英语水平观察，约150–300字，最多不超过350字。\n"
        "要求：\n"
        "1. 综合描述当前英语表现：表达流畅度、句式复杂度、词汇范围、语法准确性，以及理解与衔接情况。\n"
        "2. 点出1–2个最值得优先改进的薄弱点，并用自然语言说明适合的回复难度倾向。\n"
        "3. 只做概括，不逐条复述消息；不输出用户名、账号、联系方式等隐私信息。\n"
        "4. 如果注明样本较少，请在正文开头明确说“样本较少，仅为初步观察”，并将正文控制在150字以内。"
    )
    sample_note = (
        "样本提示：样本较少，请正文开头明确注明“样本较少，仅为初步观察”，并将正文控制在150字以内。"
        if sample_limited
        else "样本提示：样本量正常，直接给出当前观察。"
    )
    user_prompt = (
        f"统计窗口：{start_str} 至 {end_str}（{window_label}）\n"
        f"用户英文消息数：{int(collected['message_count'])}，英文单词数约：{int(collected['word_count'])}\n"
        f"{sample_note}\n"
        "以下是按时间顺序整理的用户英文消息：\n"
        + "\n".join(str(line) for line in collected["lines"])
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def parse_report_output(raw_text: str) -> tuple[float | None, str]:
    lines = [line.rstrip() for line in str(raw_text or "").strip().splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return None, ""
    match = REPORT_SCORE_LINE_RE.match(lines[0])
    if match:
        score = clamp_difficulty(match.group(1))
        body = "\n".join(lines[1:]).strip()
        return score, body or str(raw_text).strip()
    return None, str(raw_text).strip()


def short_stream_label(stream_id: str) -> str:
    text = str(stream_id or "").strip()
    if len(text) <= 18:
        return text
    return f"{text[:8]}…{text[-6:]}"


def build_stream_label(info: Mapping[str, Any]) -> str:
    """从宿主会话信息构造人类可读的标签，缺失名称时返回空字符串。"""
    group_id = str(info.get("group_id") or "").strip()
    chat_type = str(info.get("chat_type") or "").strip().lower()
    is_group = bool(info.get("is_group_session")) or chat_type == "group" or bool(group_id)
    if is_group:
        name = str(info.get("group_name") or "").strip() or group_id
        return f"群聊 · {name[:24]}" if name else ""
    name = (
        str(info.get("user_cardname") or "").strip()
        or str(info.get("user_nickname") or "").strip()
        or str(info.get("user_id") or "").strip()
    )
    return f"私聊 · {name[:24]}" if name else ""
