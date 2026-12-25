"""英语陪练插件的会话状态、难度计算与原子持久化工具。"""

from __future__ import annotations

import json
import logging
import math
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

LOGGER = logging.getLogger(__name__)

STATE_FILE_NAME = "english_mode_state.json"
DEFAULT_DIFFICULTY = 4.0
MIN_DIFFICULTY = 1.0
MAX_DIFFICULTY = 10.0
DIFFICULTY_EARLY_TURNS = 2
DIFFICULTY_EARLY_STEP = 2.0
DIFFICULTY_STEP = 1.0
GROWTH_WINDOW_SEC = 7 * 24 * 60 * 60
PRACTICE_DAY_LIMIT = 400
LEVEL_HISTORY_LIMIT = 300
MAX_TRACKED_STREAMS = 200


def atomic_write_json(path: Path, payload: Any) -> None:
    """通过临时文件 + os.replace 原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex}")
    try:
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def backup_corrupt_file(path: Path) -> None:
    """把无法解析的 JSON 文件改名备份。"""
    try:
        if not path.is_file():
            return
        backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
        os.replace(path, backup)
    except OSError:
        LOGGER.debug("备份损坏文件失败: %s", path)


def clamp_difficulty(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(min(MAX_DIFFICULTY, max(MIN_DIFFICULTY, number)), 1)


def parse_requested_difficulty(value: Any) -> float | None:
    """校验 Planner 传入的 difficulty；越界、空值或非法值视为未提供。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < MIN_DIFFICULTY or number > MAX_DIFFICULTY:
        return None
    return round(number, 1)


def normalize_level_entry(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        score = clamp_difficulty(value.get("score"))
        if score is None:
            return None
        raw_turns = value.get("turns", 0)
        if isinstance(raw_turns, bool):
            raw_turns = 0
        try:
            turns = max(0, int(raw_turns))
        except (TypeError, ValueError):
            turns = 0
        return {"score": score, "turns": turns}
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        score = clamp_difficulty(value)
        if score is not None:
            return {"score": score, "turns": 0}
    return None


def iso_to_ts(value: Any) -> float | None:
    try:
        ts = datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return ts if math.isfinite(ts) and ts > 0 else None


def local_date_from_iso(value: Any) -> str:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return ""
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.date().isoformat()


def today_local_date() -> str:
    return datetime.now().astimezone().date().isoformat()


def normalize_history_record(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    try:
        ts = float(value.get("ts"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    score = clamp_difficulty(value.get("score"))
    if score is None:
        return None
    raw_turns = value.get("turns", 0)
    if isinstance(raw_turns, bool):
        raw_turns = 0
    try:
        turns = max(0, int(raw_turns))
    except (TypeError, ValueError):
        turns = 0
    return {"ts": round(ts, 3), "score": score, "turns": turns}


def difficulty_step(turns: int) -> float:
    return DIFFICULTY_EARLY_STEP if turns < DIFFICULTY_EARLY_TURNS else DIFFICULTY_STEP


def compute_practice_stats(
    practice_days: list[str],
    level_history: list[Any],
    *,
    active: bool,
    fallback_score: float,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """根据打卡日期与难度历史计算连续天数及近 7 天成长文案。"""
    current_ts = time.time() if now_ts is None else float(now_ts)
    today = datetime.fromtimestamp(current_ts).date()
    days: set[Any] = set()
    for raw_day in practice_days:
        try:
            days.add(datetime.strptime(str(raw_day), "%Y-%m-%d").date())
        except ValueError:
            continue
    cursor = today if today in days else (today - timedelta(days=1) if (today - timedelta(days=1)) in days else None)
    streak = 0
    while cursor is not None and cursor in days:
        streak += 1
        cursor -= timedelta(days=1)
    practice_dates = [item.isoformat() for item in sorted(days)]
    cutoff = current_ts - GROWTH_WINDOW_SEC
    records: list[dict[str, Any]] = []
    for raw in level_history:
        record = normalize_history_record(raw)
        if record is not None:
            records.append(record)
    records.sort(key=lambda item: item["ts"])
    if records:
        older = [item for item in records if item["ts"] < cutoff]
        baseline = older[-1]["score"] if older else records[0]["score"]
        recent = [item for item in records if item["ts"] >= cutoff]
        end_score = recent[-1]["score"] if recent else baseline
        highest = max([baseline] + [item["score"] for item in recent])
        if abs(end_score - baseline) < 0.05:
            growth_text = f"近 7 天保持 {end_score:.1f} / 10"
        else:
            growth_text = f"近 7 天 {baseline:.1f} → {end_score:.1f} · 最高 {highest:.1f} / 10"
    elif active:
        growth_text = f"近 7 天保持 {float(fallback_score):.1f} / 10"
    else:
        growth_text = "暂无难度变化记录"
    return {
        "streak_days": streak,
        "streak_text": f"{streak} 天",
        "practice_dates": practice_dates,
        "growth_text": growth_text,
    }


def _stream_last_activity_ts(
    stream_id: str,
    level_history: Mapping[str, list[dict[str, Any]]],
    practice_days: Mapping[str, list[str]],
    reports: Mapping[str, dict[str, Any]],
) -> float:
    latest = 0.0
    history = level_history.get(stream_id)
    if isinstance(history, list):
        for item in history:
            if not isinstance(item, Mapping):
                continue
            try:
                ts = float(item.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if math.isfinite(ts) and ts > latest:
                latest = ts
    report = reports.get(stream_id)
    if isinstance(report, Mapping):
        try:
            gen_ts = float(report.get("generated_at") or 0)
        except (TypeError, ValueError):
            gen_ts = 0.0
        if math.isfinite(gen_ts) and gen_ts > latest:
            latest = gen_ts
    days = practice_days.get(stream_id)
    if isinstance(days, list) and days:
        try:
            day_ts = datetime.strptime(str(days[-1]), "%Y-%m-%d").timestamp()
            if math.isfinite(day_ts) and day_ts > latest:
                latest = day_ts
        except (ValueError, OSError, OverflowError):
            pass
    return latest


def prune_stream_maps(
    active_streams: Mapping[str, Any],
    last_stream_id: str,
    level_history: Mapping[str, list[dict[str, Any]]],
    practice_days: Mapping[str, list[str]],
    reports: Mapping[str, dict[str, Any]],
    *maps_to_prune: dict[str, Any],
    max_streams: int = MAX_TRACKED_STREAMS,
) -> int:
    """将各会话字典的总会话数裁剪到 max_streams 内；永不驱逐活跃会话与 last_stream_id。"""
    if max_streams <= 0:
        return 0
    all_ids: set[str] = set()
    for mapping in maps_to_prune:
        all_ids.update(str(k) for k in mapping.keys())
    if len(all_ids) <= max_streams:
        return 0
    protected = {str(k) for k in active_streams.keys()}
    if last_stream_id:
        protected.add(str(last_stream_id))
    candidates = [sid for sid in all_ids if sid not in protected]
    if not candidates:
        return 0
    keep_budget = max(0, max_streams - len(protected))
    if len(candidates) <= keep_budget:
        return 0
    candidates.sort(
        key=lambda sid: (
            _stream_last_activity_ts(sid, level_history, practice_days, reports),
            sid,
        ),
        reverse=True,
    )
    evict = candidates[keep_budget:]
    for sid in evict:
        for mapping in maps_to_prune:
            mapping.pop(sid, None)
    return len(evict)
