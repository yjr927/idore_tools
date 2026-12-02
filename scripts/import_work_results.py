#!/usr/bin/env python3
"""Validate and merge a bounded ChatGPT Work public-video observation.

Input v1 has exactly schema_version, run_id, observed_at, status, message, videos.
Each video has exactly url, title, kind, original_watched, motion_summary, checks,
recreation_notes, published_at, published_text, metrics, related_videos, music_name.
Input v3 adds optional original public metric labels and requires observed motion
feasibility plus two independently watched remakes. Existing v1/v2 runs can replay.
v3 also accepts optional participant_count, an observed 1..20 or null. New runs
accept male-role solo motion or exactly two-person dance; old runs replay unchanged.
Input v2 adds trend_category, material_group and transformation to each video;
it selects at most four videos and two per topic per America/New_York day.
Same-day rechecks keep the existing reservation. Reservations outlive run history.
checks contains solo/repetitive/fixed_camera (boolean or null). metrics contains
views/likes/comments/shares (finite nonnegative number or null). Related records
contain url/original_watched/same_pattern/note. All dates require a timezone.

Only watched evidence can establish motion_verified; trend_verified additionally
requires two watched same-pattern examples from two other distinct authors. These
fields are derived here and cannot be supplied in the input. No network calls.

Every retained run carries immutable video_snapshots from that observation, so
history does not depend on today's candidate titles or metrics. The newest 90
runs are retained; each video retains its newest 30 detailed observations.
"""
from __future__ import annotations

import argparse
import copy
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

try:
    from scripts.trend_quality import PublicPageError, canonical_video, collection_eligible, evidence_qualified_trend, observed_count_matches, reproducible_observation
except ModuleNotFoundError:  # CLI entry point from scripts/
    from trend_quality import PublicPageError, canonical_video, collection_eligible, evidence_qualified_trend, observed_count_matches, reproducible_observation


TOP_KEYS = {"schema_version", "run_id", "observed_at", "status", "message", "videos"}
VIDEO_KEYS = {"url", "title", "kind", "original_watched", "motion_summary", "checks",
              "recreation_notes", "published_at", "published_text", "metrics",
              "related_videos", "music_name"}
CLASSIFICATION_KEYS = ("trend_category", "material_group", "transformation")
TOPICS = ("kpop", "virtual_idol")
MATERIAL_GROUPS = ("male", "female", "mixed", "unknown")
TRANSFORMATIONS = ("makeup", "outfit", "makeup_and_outfit", "none", "unknown")
COLLECTION_TIME_ZONE = ZoneInfo("America/New_York")
CHECK_KEYS = {"solo", "repetitive", "fixed_camera"}
METRIC_KEYS = {"views", "likes", "comments", "shares"}
RELATED_KEYS = {"url", "original_watched", "same_pattern", "note"}
STATUSES = {"succeeded", "partial", "empty", "blocked", "failed"}
MAX_INPUT_BYTES = 256 * 1024
MAX_RUNS = 90
MAX_DAILY_VIDEOS = 4
MAX_TOPIC_VIDEOS = 2
SOURCE = "ChatGPT Work 云端浏览器"
SNAPSHOT_KEYS = (
    "id", "video_id", "url", "title", "author", "kind", "original_watched",
    "motion_summary", "checks", "participant_count", "recreation_notes", "published_at", "published_text",
    "metrics", "metric_display", "qualified_trend", "related_videos", "music_name", "motion_verified", "trend_verified",
    "source", "source_url", "source_kind", "assessment", "assessment_note",
)


class WorkResultError(ValueError):
    """Public validation error; never includes user-provided field values."""


def exact_object(value, keys, label):
    if not isinstance(value, dict) or set(value) != keys:
        raise WorkResultError(label + " 字段不完整或包含不支持的字段。")
    return value


def public_text(value, label, maximum, required=False):
    if not isinstance(value, str) or len(value) > maximum or any(
            ord(char) < 32 and char not in "\n\r\t" for char in value):
        raise WorkResultError(label + " 必须是长度受限的公开文字。")
    if required and not value.strip():
        raise WorkResultError(label + " 不能为空。")
    return value.strip()


def date_value(value, label, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or len(value) > 50 or "T" not in value:
        raise WorkResultError(label + " 必须是带时区的 ISO 8601 时间。")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise WorkResultError(label + " 必须是带时区的 ISO 8601 时间。") from None


def optional_bool(value, label):
    if value is not None and type(value) is not bool:
        raise WorkResultError(label + " 必须为 true、false 或 null。")
    return value


def watched(value):
    if type(value) is not bool:
        raise WorkResultError("original_watched 必须为 true 或 false。")
    return value


def public_url(value):
    try:
        return canonical_video(value)
    except (PublicPageError, TypeError, ValueError):
        raise WorkResultError("只接受完整的 HTTPS TikTok 单条视频链接。") from None


def metric(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 1e15 or not math.isfinite(value):
        raise WorkResultError("互动数据必须为有限的非负数字或 null。")
    return value


def validate_payload(payload):
    intervention = isinstance(payload, dict) and payload.get("schema_version") == 3 and "action_required" in payload
    exact_object(payload, TOP_KEYS | {"action_required"} if intervention else TOP_KEYS, "Work 结果")
    version = payload["schema_version"]
    if type(version) is not int or version not in (1, 2, 3):
        raise WorkResultError("不支持的 Work 结果版本。")
    ident = payload["run_id"]
    if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}", ident):
        raise WorkResultError("run_id 必须是 1–100 位字母、数字或常见分隔符。")
    stamp = date_value(payload["observed_at"], "observed_at")
    status = payload["status"]
    if not isinstance(status, str) or status not in STATUSES:
        raise WorkResultError("Work 采集状态无效。")
    if intervention and (status != "blocked" or payload["action_required"] != "human_verification"):
        raise WorkResultError("action_required 只接受 blocked 记录中的 human_verification。")
    message = public_text(payload["message"], "message", 1000, True)
    videos = payload["videos"]
    maximum = MAX_DAILY_VIDEOS if version >= 2 else 8
    if not isinstance(videos, list) or len(videos) > maximum:
        raise WorkResultError(f"每次 Work v{version} 结果最多包含 {maximum} 条视频。")
    if (status in ("succeeded", "partial")) != bool(videos):
        raise WorkResultError("成功或部分成功必须有视频；empty、blocked、failed 不得包含视频。")
    cleaned, seen, topics = [], set(), {}
    for video in videos:
        keys = VIDEO_KEYS | set(CLASSIFICATION_KEYS) if version >= 2 else VIDEO_KEYS
        if version == 3:
            keys = keys | {"metric_display"}
            if isinstance(video, dict) and "participant_count" in video:
                keys = keys | {"participant_count"}
        exact_object(video, keys, "视频")
        url, author, video_id = public_url(video["url"])
        if video_id in seen:
            raise WorkResultError("本次结果包含重复的原视频。")
        seen.add(video_id)
        kind = video["kind"]
        if not isinstance(kind, str) or kind not in ("hands", "transition", "pov"):
            raise WorkResultError("视频 kind 必须为 hands、transition 或 pov。")
        seen_original = watched(video["original_watched"])
        classification = {}
        if version >= 2:
            for field, choices in (("trend_category", TOPICS), ("material_group", MATERIAL_GROUPS),
                                   ("transformation", TRANSFORMATIONS)):
                if not isinstance(video[field], str) or video[field] not in choices:
                    raise WorkResultError("视频 " + field + " 分类无效。")
                classification[field] = video[field]
            topic = classification["trend_category"]
            topics[topic] = topics.get(topic, 0) + 1
            if topics[topic] > MAX_TOPIC_VIDEOS:
                raise WorkResultError("每批最多两条 K-pop 和两条虚拟偶像视频。")
            if not seen_original and classification["transformation"] != "unknown":
                raise WorkResultError("尚未观看原片时，transformation 必须为 unknown。")
        checks = exact_object(video["checks"], CHECK_KEYS, "checks")
        checks = {key: optional_bool(checks[key], "checks") for key in sorted(CHECK_KEYS)}
        if "participant_count" in video:
            count = video["participant_count"]
            if count is not None and (type(count) is not int or not 1 <= count <= 20):
                raise WorkResultError("participant_count 必须为 1–20 的实际观察整数或 null。")
            if count is not None and (not seen_original or checks["solo"] is not (count == 1)):
                raise WorkResultError("participant_count 需实看原片，且必须与 checks.solo 一致。")
            classification["participant_count"] = count
        metrics = exact_object(video["metrics"], METRIC_KEYS, "metrics")
        metrics = {key: metric(metrics[key]) for key in sorted(METRIC_KEYS)}
        published = date_value(video["published_at"], "published_at", True)
        if published and datetime.fromisoformat(published) > datetime.fromisoformat(stamp):
            raise WorkResultError("原视频发布时间不能晚于观察时间。")
        related = video["related_videos"]
        if not isinstance(related, list) or len(related) > 5:
            raise WorkResultError("每条原视频最多包含 5 条跟拍示例。")
        related_clean, related_ids = [], {video_id}
        for example in related:
            exact_object(example, RELATED_KEYS, "跟拍示例")
            example_url, _, example_id = public_url(example["url"])
            if example_id in related_ids:
                raise WorkResultError("跟拍示例重复或指向原视频本身。")
            related_ids.add(example_id)
            related_clean.append({"url": example_url,
                "original_watched": watched(example["original_watched"]),
                "same_pattern": optional_bool(example["same_pattern"], "same_pattern"),
                "note": public_text(example["note"], "跟拍 note", 500)})
        if version == 3:
            displays = exact_object(video["metric_display"], {"views", "likes"}, "metric_display")
            classification["metric_display"] = {k: None if v is None else public_text(v, "metric_display", 40)
                                                for k, v in displays.items()}
            for key, label in classification["metric_display"].items():
                if label and metrics[key] is not None and not observed_count_matches(label, metrics[key]):
                    raise WorkResultError("页面指标文字与对应数值不一致；没有看到的指标应填写 null。")
        cleaned.append({**classification, "url": url, "title": public_text(video["title"], "title", 300, True),
            "kind": kind, "original_watched": seen_original,
            "motion_summary": public_text(video["motion_summary"], "motion_summary", 2000),
            "checks": checks, "recreation_notes": public_text(video["recreation_notes"], "recreation_notes", 2000),
            "published_at": published, "published_text": public_text(video["published_text"], "published_text", 100),
            "metrics": metrics, "related_videos": related_clean,
            "music_name": public_text(video["music_name"], "music_name", 300)})
        if version == 3 and not evidence_qualified_trend(cleaned[-1]):
            raise WorkResultError("候选需实看原片、记录人数及可复刻的动作依据，并核实至少两位不同其他创作者的同玩法跟拍。")
    return {**({"action_required": "human_verification"} if intervention else {}), "schema_version": version, "run_id": ident, "observed_at": stamp, "status": status,
            "message": message, "videos": cleaned}


def normalized_video(video, stamp):
    url, author, video_id = public_url(video["url"])
    motion = (video["original_watched"] and bool(video["motion_summary"])
              and video["checks"]["solo"] is True and video["checks"]["repetitive"] is True)
    other_authors = {
        public_url(example["url"])[1].lower() for example in video["related_videos"]
        if example["original_watched"] and example["same_pattern"] is True
        and public_url(example["url"])[1].lower() != author.lower()
    }
    trend = video["original_watched"] and len(other_authors) >= 2
    note = video["motion_summary"] if video["original_watched"] else "原片尚未观看；动作与跟拍仍待核验。"
    quality = {"qualified_trend": evidence_qualified_trend(video)} if "metric_display" in video else {}
    if "metric_display" in video:
        motion = reproducible_observation(video)
        trend = evidence_qualified_trend(video)
    return {**copy.deepcopy(video), **quality, "id": "tiktok-" + video_id, "video_id": video_id,
        "author": author, "kinds": [video["kind"]], "url": url,
        "first_seen_at": stamp, "last_seen_at": stamp, "duration": None, "music_id": "",
        "source": SOURCE, "source_url": url, "source_kind": "chatgpt_work", "search_query": "",
        "assessment": "已看原片的动作候选" if motion else "待核验候选", "assessment_note": note,
        "motion_verified": bool(motion), "trend_verified": bool(trend), "favorite": False,
        "availability": "Work 已观看原片" if video["original_watched"] else "仅发现链接；原片待观看"}


def _timestamp(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return float("-inf")


def video_snapshots(clean):
    """Capture only the validated observation, never current candidate state."""
    snapshots = []
    for video in clean["videos"]:
        row = normalized_video(video, clean["observed_at"])
        snapshots.append({**{key: copy.deepcopy(row[key]) for key in SNAPSHOT_KEYS + CLASSIFICATION_KEYS if key in row},
                          "observed_at": clean["observed_at"]})
    return snapshots


def enrich_existing_run(previous, clean):
    """Backfill exact replayed observations without changing recorded run facts.

    A matching fingerprint was checked by the caller. Other legacy runs cannot
    be reconstructed from today's candidates and are deliberately left alone.
    """
    result = copy.deepcopy(previous)
    for run in result.get("runs", []):
        if not isinstance(run, dict) or not (run.get("run_id") == clean["run_id"] or run.get("id") == clean["run_id"]):
            continue
        if "video_snapshots" not in run:
            run["video_snapshots"] = video_snapshots(clean)
        # This records input ingestion, not a successful website publication.
        run.setdefault("ingestion_status", "imported")
    result["runs"] = result.get("runs", [])[:MAX_RUNS]
    return result


def collection_day(stamp):
    """Use the same New York calendar day for offsets and daylight saving time."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(COLLECTION_TIME_ZONE).date().isoformat()


def daily_selections(previous, clean):
    """Reserve v2 selections across run IDs without relying on retained history.

    The ledger stores IDs only and is deliberately not trimmed with the 90 runs.
    Retained v2 snapshots also rebuild missing reservations. Reclassifying the
    same URL cannot free its previous topic's slot for a different video.
    """
    previous_ledger = previous.get("work_daily_selections", {})
    if not isinstance(previous_ledger, dict):
        raise WorkResultError("已有每日采集记录格式无效。")
    ledger = {}

    def reserve(day, topic, ident):
        try:
            if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
                raise ValueError()
        except (ValueError, TypeError):
            raise WorkResultError("已有每日采集日期无效。") from None
        if topic not in TOPICS or not isinstance(ident, str) or not re.fullmatch(r"tiktok-\d{10,25}", ident):
            raise WorkResultError("已有每日采集分类或视频编号无效。")
        slots = ledger.setdefault(day, {})
        reserved = slots.setdefault(topic, [])
        if ident in reserved:
            return
        if len(reserved) >= MAX_TOPIC_VIDEOS:
            raise WorkResultError("该纽约日期此类别名额已满；每天最多两条 K-pop 和两条虚拟偶像。")
        if ident not in {item for values in slots.values() for item in values} and len(
                {item for values in slots.values() for item in values}) >= MAX_DAILY_VIDEOS:
            raise WorkResultError("该纽约日期已收录四条不同原视频。")
        reserved.append(ident)

    for day, slots in previous_ledger.items():
        if not isinstance(slots, dict) or any(topic not in TOPICS for topic in slots):
            raise WorkResultError("已有每日采集记录格式无效。")
        for topic, values in slots.items():
            # Earlier v2 stored one ID string per topic. Normalize it while
            # retaining every old reservation, independently of trimmed runs.
            values = [values] if isinstance(values, str) else values
            if not isinstance(values, list):
                raise WorkResultError("已有每日采集分类或视频编号无效。")
            for ident in values:
                reserve(day, topic, ident)
    for run in previous.get("runs", []):
        if not isinstance(run, dict):
            continue
        snapshots = run.get("video_snapshots", [])
        if not isinstance(snapshots, list):
            continue
        for snapshot in snapshots:
            if not isinstance(snapshot, dict) or not all(key in snapshot for key in CLASSIFICATION_KEYS):
                continue
            stamp = snapshot.get("observed_at") or run.get("observed_at") or run.get("started_at")
            try:
                day = collection_day(date_value(stamp, "已保存观察时间"))
            except WorkResultError:
                raise WorkResultError("已有每日采集观察时间无效。") from None
            reserve(day, snapshot["trend_category"], snapshot.get("id"))
    day = collection_day(clean["observed_at"])
    for video in clean["videos"]:
        reserve(day, video["trend_category"], "tiktok-" + public_url(video["url"])[2])
    return ledger


def merge_work_results(previous, payload):
    """Only current, evidence-qualified observations can create a new nonempty run."""
    clean = validate_payload(payload)
    if not isinstance(previous, dict) or not isinstance(previous.get("runs", []), list):
        raise WorkResultError("已有候选库格式无效。")
    ident = clean["run_id"]
    imports = previous.get("work_imports", {})
    replay = isinstance(imports, dict) and ident in imports or any(isinstance(r, dict)
        and ident in (r.get("id"), r.get("run_id")) for r in previous.get("runs", []))
    if clean["schema_version"] < 3 and clean["videos"]:
        if not replay:
            raise WorkResultError("新的非空采集必须使用 v3，附上原片动作观察、可复刻依据和跨作者跟拍证据。")
    if clean["videos"] and not replay and not all(collection_eligible(video) for video in clean["videos"]):
        raise WorkResultError("新采集只收录适合男生角色的单人动作或明确两人的舞蹈；双人必须实看并填写 participant_count: 2。")
    return _merge_observation(previous, clean)


def _merge_observation(previous, clean):
    """Preserve immutable historical records and apply a validated observation."""
    if not isinstance(previous, dict) or not isinstance(previous.get("videos", []), list) or not isinstance(previous.get("runs", []), list):
        raise WorkResultError("已有候选库格式无效。")
    fingerprint = hashlib.sha256(json.dumps(clean, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    imports = previous.get("work_imports", {})
    if not isinstance(imports, dict):
        raise WorkResultError("已有 Work 导入记录格式无效。")
    if clean["run_id"] in imports:
        if imports[clean["run_id"]] == fingerprint:
            return enrich_existing_run(previous, clean)
        raise WorkResultError("该 run_id 已用于不同结果，请使用新的 run_id。")
    for prior in previous.get("runs", []):
        if isinstance(prior, dict) and (prior.get("run_id") == clean["run_id"] or prior.get("id") == clean["run_id"]):
            if prior.get("payload_sha256") == fingerprint:
                return enrich_existing_run(previous, clean)
            raise WorkResultError("该 run_id 已用于不同结果，请使用新的 run_id。")
    result = copy.deepcopy(previous)
    result.setdefault("videos", []); result.setdefault("runs", [])
    if clean["schema_version"] >= 2:
        result["work_daily_selections"] = daily_selections(previous, clean)
    by_id = {row.get("id"): row for row in result["videos"] if isinstance(row, dict)}
    stamp, added = clean["observed_at"], 0
    for video in clean["videos"]:
        row = normalized_video(video, stamp)
        observation = {"run_id": clean["run_id"], "observed_at": stamp,
            **{key: copy.deepcopy(row[key]) for key in ("metrics", "metric_display", "qualified_trend", "original_watched", "motion_summary",
                "checks", "participant_count", "recreation_notes", "related_videos", "motion_verified", "trend_verified") + CLASSIFICATION_KEYS if key in row}}
        existing = by_id.get(row["id"])
        if existing is None:
            row["observations"] = [observation]
            result["videos"].append(row); by_id[row["id"]] = row; added += 1
        else:
            observations = existing.get("observations", [])
            if not isinstance(observations, list): observations = []
            observations = observations + [observation]
            observations.sort(key=lambda item: _timestamp(item.get("observed_at")) if isinstance(item, dict) else float("-inf"))
            observations = observations[-30:]
            if _timestamp(stamp) >= _timestamp(existing.get("last_seen_at")):
                keep = {"first_seen_at": existing.get("first_seen_at", stamp), "favorite": existing.get("favorite", False)}
                kinds = list(dict.fromkeys(existing.get("kinds", [existing.get("kind")]) + [row["kind"]]))
                # An omitted optional count belongs to this observation; do not
                # combine a stale exact count with newly observed solo/group.
                if "participant_count" not in row:
                    existing.pop("participant_count", None)
                existing.update(row); existing.update(keep); existing["kinds"] = [kind for kind in kinds if kind]
            existing["observations"] = observations
    source_urls = list(dict.fromkeys([url for video in clean["videos"] for url in
        [video["url"]] + [example["url"] for example in video["related_videos"]]]))
    run = {"id": clean["run_id"], "run_id": clean["run_id"], "payload_sha256": fingerprint,
        "collector": "chatgpt_work", "status": clean["status"], "kind": "all", "query": "",
        "started_at": stamp, "finished_at": stamp, "observed_at": stamp,
        "found": len(clean["videos"]), "added": added, "message": clean["message"],
        "ingestion_status": "imported", "video_snapshots": video_snapshots(clean),
        "sources": [{"name": SOURCE, "url": url, "status": "ok", "found": 1} for url in source_urls]}
    if "action_required" in clean:
        run["action_required"] = clean["action_required"]
    result["runs"].append(run)
    result["runs"].sort(key=lambda row: _timestamp(row.get("observed_at") or row.get("started_at")), reverse=True)
    result["runs"] = result["runs"][:MAX_RUNS]
    if _timestamp(stamp) >= _timestamp(result.get("last_attempt_at")):
        result.update(collector="chatgpt_work", last_attempt_at=stamp)
    if clean["videos"] and _timestamp(stamp) >= _timestamp(result.get("last_success_at")):
        result["last_success_at"] = stamp
    result.setdefault("work_imports", {})[clean["run_id"]] = fingerprint
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("work-results/latest.json"))
    parser.add_argument("--output", type=Path, default=Path("site/data/discovery.json"))
    args = parser.parse_args(argv)
    if not args.input.is_file():
        print("No Work result file; published candidate data unchanged.")
        return 0
    try:
        if args.input.stat().st_size > MAX_INPUT_BYTES:
            raise WorkResultError("Work 结果文件超过允许大小。")
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        previous = json.loads(args.output.read_text(encoding="utf-8")) if args.output.exists() else {"videos": [], "runs": []}
        merged = merge_work_results(previous, payload)
        serialized = json.dumps(merged, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    except (OSError, ValueError, TypeError, OverflowError):
        print("Work result validation failed; candidate data unchanged.", file=sys.stderr)
        return 1
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(serialized, encoding="utf-8")
        temporary.replace(args.output)
    except OSError:
        temporary.unlink(missing_ok=True)
        print("Work result could not be saved; previous candidate data retained.", file=sys.stderr)
        return 1
    print("Validated Work observation imported.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
