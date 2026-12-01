"""服务层：编排候选暂存、确认、分析、建议、复测与学生数据治理。

所有公开方法返回统一 envelope（设计 §16）：{ok, data, warnings, error, trace_id}。
写操作支持 idempotency_key；未确认候选绝不进入分析与画像。
"""

import hashlib
import json
import os
import sqlite3
import traceback
import uuid
from datetime import timedelta
from functools import wraps
from inspect import signature
from pathlib import Path
from typing import Any

from good_student import __version__, analysis, clock, knowledge, recommendations, validation
from good_student import migrate_legacy as legacy_migrator
from good_student.errors import GoodStudentError
from good_student.models import (
    CONFIRM_EDIT_FIELDS,
    CORRECTION_STATUSES,
    DEFAULT_CANDIDATE_TTL_HOURS,
    ERROR_REASON_LABELS,
    LOW_CONFIDENCE_THRESHOLD,
    PASS_ACCURACY_THRESHOLD,
    CandidateStatus,
)
from good_student.storage import Store

TOOLS = [
    "good_student_capabilities",
    "good_student_list_students",
    "good_student_create_student",
    "good_student_record_scores",
    "good_student_list_scores",
    "good_student_ingest_candidates",
    "good_student_list_pending",
    "good_student_confirm_questions",
    "good_student_analyze",
    "good_student_create_plan",
    "good_student_record_reassessment",
    "good_student_weekly_brief",
    "good_student_export_student",
    "good_student_delete_student",
    "good_student_doctor",
]


def _ok(data: Any, warnings: list[str] | None = None) -> dict:
    return {
        "ok": True,
        "data": data,
        "warnings": warnings or [],
        "error": None,
        "trace_id": str(uuid.uuid4()),
    }


def _err(code: str, message: str, details: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"ok": False, "data": None, "warnings": [], "error": error, "trace_id": str(uuid.uuid4())}


def _envelope(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except GoodStudentError as exc:
            return _err(exc.code, exc.message, exc.details)
        except sqlite3.Error as exc:
            return _err("persistence_error", f"本地存储操作失败，原数据未覆盖：{exc}")
        except Exception as exc:  # noqa: BLE001 — LLM 宿主必须始终收到 envelope
            # 未知缺陷降级为 internal_error（写入事务已在 storage.tx 回滚），
            # traceback 落 stderr 供本地排查，不回传给宿主模型完整细节。
            traceback.print_exc()
            return _err("internal_error", f"内部错误：{type(exc).__name__}: {exc}")

    return wrapper


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))



def _idempotent_write(method):
    """Serialize a keyed write and its receipt in one SQLite transaction."""
    parameters = signature(method)

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        bound = parameters.bind(self, *args, **kwargs)
        bound.apply_defaults()
        supplied = bound.arguments
        key = supplied["idempotency_key"]
        if key is not None and not isinstance(key, str):
            raise GoodStudentError("invalid_argument", "idempotency_key 必须为字符串")
        if not key or (method.__name__ == "delete_student" and supplied["confirm_phrase"] is None):
            return method(self, *args, **kwargs)
        student = supplied.get("student_id", "")
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
        scoped_key = f"v2/{_canonical(student)}/{method.__name__}/{key_hash}"
        request = {name: value for name, value in supplied.items() if name not in ("self", "idempotency_key")}
        request_hash = hashlib.sha256(_canonical(request).encode("utf-8")).hexdigest()
        with self.store.tx(immediate=True):
            cached = self.store.idempotency_get(scoped_key)
            if cached is not None:
                if cached["request_hash"] != request_hash:
                    raise GoodStudentError("invalid_argument", "同一个 idempotency_key 不能用于不同请求内容")
                response = cached["receipt"]
                response["warnings"].append("idempotent_replay")
                return response
            if self.store.idempotency_get(key) is not None:
                raise GoodStudentError("invalid_argument", "该键来自旧版本，请先核对已有记录再使用新键")
            response = method(self, *args, **kwargs)
            if response["ok"]:
                self.store.idempotency_put(scoped_key, {"request_hash": request_hash, "receipt": response})
            return response

    return wrapper

def _content_hash(batch: dict, captured_at: str | None) -> str:
    material = {
        "source": batch["source"],
        "captured_at": captured_at,
        "questions": batch["questions"],
    }
    return hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()


def _question_anchor(question: dict) -> tuple:
    """Evidence within one source. Model confidence and guessed labels can change on retry."""
    return (question["source_locator"], question.get("question_text"), question.get("student_answer"),
            (question.get("subject") or {}).get("value"))


_SUPPLEMENT_LABELS = {"subject": "科目", "question_text": "完整题干或缺失条件",
                      "student_answer": "学生原作答", "correct_answer": "参考答案", "is_wrong": "原题对错"}


def _supplement_fields(payload: dict) -> list[str]:
    uncertain = set(payload.get("uncertain_fields") or [])
    if not (payload.get("subject") or {}).get("value", "").strip():
        uncertain.add("subject")
    if not (payload.get("question_text") or "").strip():
        uncertain.add("question_text")
    return [key for key in _SUPPLEMENT_LABELS if key in uncertain]


def _supplement_prompt(fields: list[str]) -> str:
    return "请用文字一并核对或补充" + "、".join(_SUPPLEMENT_LABELS[field] for field in fields) + "。"


def _supplied_supplement(field: str, edits: dict) -> bool:
    if field not in edits:
        return False
    value = edits[field]
    if field == "is_wrong":
        return isinstance(value, bool)
    if value is None:
        return field in ("student_answer", "correct_answer")
    return isinstance(value, str) and bool(value.strip())


def _require_student(store: Store, student_id: str) -> dict:
    student = store.get_student(student_id)
    if not student:
        raise GoodStudentError("not_found", f"学生不存在：{student_id}")
    return student


def _normalized_now(now: str | None) -> str:
    """归一化调用方传入的 now（仅测试与工具注入使用）；统一 UTC，保证字典序即时间序。"""
    if now is None:
        return clock.iso()
    try:
        return clock.to_utc_iso(now)
    except (TypeError, ValueError) as exc:
        raise GoodStudentError("invalid_argument", f"now 不是合法时间：{exc}") from exc


class Service:
    DATA_DIR_ENV = "GOOD_STUDENT_DATA"

    def __init__(self, data_dir: str | Path | None = None):
        resolved = data_dir or os.environ.get(self.DATA_DIR_ENV) or Path.home() / ".good-student"
        self.data_dir = Path(resolved)
        self.store = Store(self.data_dir)

    def close(self) -> None:
        self.store.close()

    # ---- 内部工具 ----

    def _expire_now(self) -> int:
        now = clock.iso()
        with self.store.tx():
            expired = self.store.expire_candidates(now)
        return expired

    # ---- 工具实现（§16）----

    @_envelope
    def capabilities(self) -> dict:
        return _ok(
            {
                "name": "good-student",
                "version": __version__,
                "analysis_model_version": analysis.MODEL_VERSION,
                "tools": TOOLS,
                "accepted_inputs": ["image", "pdf", "text", "markdown", "csv", "json"],
                "extraction": "宿主模型负责识别，核心只接受候选 JSON（先确认后写入）",
                "storage": {"data_dir": str(self.data_dir), "backend": "sqlite-wal"},
                "schema_versions": {"candidate_batch": 1, "analysis_result": 1, "tool_response": 1},
                "candidate_ttl_hours": DEFAULT_CANDIDATE_TTL_HOURS,
            }
        )

    @_envelope
    @_idempotent_write
    def create_student(
        self,
        display_name: str,
        grade: str | None = None,
        active_subjects: list[str] | None = None,
        goals: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name) > 64:
            raise GoodStudentError("invalid_argument", "display_name 必须为 1-64 个字符")

        with self.store.tx():
            student = self.store.insert_student(
                display_name.strip(), grade, active_subjects or [], goals or []
            )
            self.store.log_event("student_created", {"student_id": student["id"]})
            resp = _ok(
                {
                    "student": {
                        "id": student["id"],
                        "display_name": student["display_name"],
                        "grade": student["grade"],
                        "active_subjects": active_subjects or [],
                        "goals": goals or [],
                    }
                }
            )
            return resp

    @_envelope
    def list_students(self) -> dict:
        """列出可继续使用的本机学生档案，不返回错题或成绩等学习内容。"""
        return _ok(
            {
                "students": [
                    {
                        "id": student["id"],
                        "display_name": student["display_name"],
                        "grade": student["grade"],
                        "active_subjects": json.loads(student["active_subjects"]),
                        "created_at": student["created_at"],
                    }
                    for student in self.store.list_students()
                ]
            }
        )

    @_envelope
    @_idempotent_write
    def record_scores(
        self,
        student_id: str,
        records: list[dict],
        idempotency_key: str | None = None,
    ) -> dict:
        """原子保存一批结构化成绩；任一项非法则整批不写入。"""
        _require_student(self.store, student_id)
        if not isinstance(records, list) or not records:
            raise GoodStudentError("invalid_argument", "records 必须为非空数组")
        if len(records) > 200:
            raise GoodStudentError("invalid_argument", "单次最多记录 200 条成绩")

        allowed_types = {"exam", "quiz", "homework", "practice", "other"}
        normalized: list[dict] = []
        for index, raw in enumerate(records):
            if not isinstance(raw, dict):
                raise GoodStudentError("invalid_argument", f"records[{index}] 必须为对象")
            subject = raw.get("subject")
            assessment_name = raw.get("assessment_name")
            if not isinstance(subject, str) or not subject.strip() or len(subject) > 64:
                raise GoodStudentError("invalid_argument", f"records[{index}].subject 必须为 1-64 个字符")
            if not isinstance(assessment_name, str) or not assessment_name.strip() or len(assessment_name) > 128:
                raise GoodStudentError(
                    "invalid_argument", f"records[{index}].assessment_name 必须为 1-128 个字符"
                )
            assessment_type = raw.get("assessment_type", "exam")
            if assessment_type not in allowed_types:
                raise GoodStudentError(
                    "invalid_argument",
                    f"records[{index}].assessment_type 必须为 exam/quiz/homework/practice/other",
                )
            score = raw.get("score")
            max_score = raw.get("max_score")
            grade_label = raw.get("grade_label")
            if score is None and (not isinstance(grade_label, str) or not grade_label.strip()):
                raise GoodStudentError(
                    "invalid_argument", f"records[{index}] 至少提供 score 或 grade_label 之一"
                )
            for field, value in (("score", score), ("max_score", max_score)):
                if value is not None and (
                    not isinstance(value, (int, float)) or isinstance(value, bool)
                ):
                    raise GoodStudentError("invalid_argument", f"records[{index}].{field} 必须为数字")
            if score is not None and score < 0:
                raise GoodStudentError("invalid_argument", f"records[{index}].score 不得小于 0")
            if max_score is not None and max_score <= 0:
                raise GoodStudentError("invalid_argument", f"records[{index}].max_score 必须大于 0")
            if score is not None and max_score is not None and score > max_score:
                raise GoodStudentError("invalid_argument", f"records[{index}].score 不得大于 max_score")
            class_rank = raw.get("class_rank")
            grade_rank = raw.get("grade_rank")
            class_size = raw.get("class_size")
            for field, value in (
                ("class_rank", class_rank),
                ("grade_rank", grade_rank),
                ("class_size", class_size),
            ):
                if value is not None and (
                    not isinstance(value, int) or isinstance(value, bool) or value < 1
                ):
                    raise GoodStudentError("invalid_argument", f"records[{index}].{field} 必须为正整数")
            if class_rank is not None and class_size is not None and class_rank > class_size:
                raise GoodStudentError(
                    "invalid_argument", f"records[{index}].class_rank 不得大于 class_size"
                )
            optional_strings: dict[str, int] = {
                "grade_label": 64,
                "term": 64,
                "notes": 1000,
                "source_ref": 512,
            }
            for field, limit in optional_strings.items():
                value = raw.get(field)
                if value is not None and (not isinstance(value, str) or len(value) > limit):
                    raise GoodStudentError(
                        "invalid_argument",
                        f"records[{index}].{field} 必须为不超过 {limit} 个字符的字符串",
                    )
            try:
                assessed_at = clock.to_utc_iso(raw["assessed_at"])
            except KeyError as exc:
                raise GoodStudentError(
                    "invalid_argument", f"records[{index}].assessed_at 为必填项"
                ) from exc
            except (TypeError, ValueError) as exc:
                raise GoodStudentError(
                    "invalid_argument", f"records[{index}].assessed_at 不是合法时间：{exc}"
                ) from exc
            normalized.append(
                {
                    "student_id": student_id,
                    "subject": subject.strip(),
                    "assessment_name": assessment_name.strip(),
                    "assessment_type": assessment_type,
                    "score": float(score) if score is not None else None,
                    "max_score": float(max_score) if max_score is not None else None,
                    "percentage": round(float(score) / float(max_score) * 100, 2)
                    if score is not None and max_score is not None
                    else None,
                    "grade_label": grade_label.strip()
                    if isinstance(grade_label, str) and grade_label.strip()
                    else None,
                    "term": raw.get("term") or None,
                    "class_rank": class_rank,
                    "grade_rank": grade_rank,
                    "class_size": class_size,
                    "assessed_at": assessed_at,
                    "notes": raw.get("notes") or None,
                    "source_ref": raw.get("source_ref") or None,
                }
            )

        with self.store.tx():
            inserted = [self.store.insert_score_record(record) for record in normalized]
            self.store.log_event(
                "scores_recorded", {"student_id": student_id, "count": len(inserted)}
            )
            resp = _ok({"student_id": student_id, "records": inserted})
            return resp

    @_envelope
    def list_scores(
        self,
        student_id: str,
        subject: str | None = None,
        assessment_type: str | None = None,
        term: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> dict:
        _require_student(self.store, student_id)
        if assessment_type is not None and assessment_type not in {
            "exam",
            "quiz",
            "homework",
            "practice",
            "other",
        }:
            raise GoodStudentError("invalid_argument", "assessment_type 筛选值不合法")
        try:
            start = clock.to_utc_iso(from_date) if from_date else None
            end = clock.to_utc_iso(to_date) if to_date else None
        except (TypeError, ValueError) as exc:
            raise GoodStudentError("invalid_argument", f"日期筛选不是合法时间：{exc}") from exc
        if start and end and start > end:
            raise GoodStudentError("invalid_argument", "from_date 不得晚于 to_date")
        records = self.store.score_records_for_student(
            student_id, subject, assessment_type, term, start, end
        )
        by_subject: dict[str, dict[str, Any]] = {}
        for record in records:
            bucket = by_subject.setdefault(
                record["subject"], {"count": 0, "percentage_count": 0, "percentage_total": 0.0}
            )
            bucket["count"] += 1
            if record["percentage"] is not None:
                bucket["percentage_count"] += 1
                bucket["percentage_total"] += record["percentage"]
        summary = {}
        for name, bucket in by_subject.items():
            percentage_count = bucket["percentage_count"]
            summary[name] = {
                "count": bucket["count"],
                "average_percentage": round(bucket["percentage_total"] / percentage_count, 2)
                if percentage_count
                else None,
                "percentage_count": percentage_count,
            }
        return _ok(
            {"student_id": student_id, "records": records, "summary_by_subject": summary}
        )

    @_envelope
    @_idempotent_write
    def ingest_candidates(
        self,
        student_id: str,
        batch: dict,
        host: str = "core",
        ttl_hours: int = DEFAULT_CANDIDATE_TTL_HOURS,
        captured_at: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        _require_student(self.store, student_id)
        errors, warnings = validation.validate_candidate_batch(batch)
        if errors:
            raise GoodStudentError(
                "schema_validation_failed", "候选批次未通过 Schema 校验，未写入任何数据", details=errors
            )
        if captured_at is not None:
            try:
                captured_at = clock.to_utc_iso(captured_at)
            except (TypeError, ValueError) as exc:
                raise GoodStudentError("invalid_argument", f"captured_at 不是合法时间：{exc}") from exc
        if not isinstance(ttl_hours, int) or isinstance(ttl_hours, bool) or not 1 <= ttl_hours <= 24 * 365:
            raise GoodStudentError(
                "invalid_argument", "ttl_hours 必须为 1 到 8760 之间的整数（小时）"
            )

        content_hash = _content_hash(batch, captured_at)
        now = clock.iso()

        with self.store.tx(immediate=True):
            self.store.expire_candidates(now)
            source = self.store.find_source_by_hash(student_id, content_hash)
            prior = self.store.candidates_at_source(
                student_id, source or batch["source"], source["captured_at"] if source else captured_at
            )
            # Older versions could leave a second, unconfirmed extraction alongside a saved correction.
            source_id = source["id"] if source else None
            prior.sort(key=lambda c: (c["attempt_id"] is None, c["source_id"] != source_id))
            indexed = {}
            for candidate in prior:
                if candidate["status"] != CandidateStatus.EXPIRED.value:
                    indexed.setdefault(_question_anchor(candidate["payload"]), candidate)
                    if candidate["attempt_id"]:
                        corrected = (candidate["source_locator"], candidate["confirmed_text"],
                                     candidate["confirmed_answer"], candidate["confirmed_subject"])
                        indexed.setdefault(corrected, candidate)
            requested = {_question_anchor(q): q for q in batch["questions"]}
            reused = [indexed[key] for key in requested if key in indexed]
            new = [q for key, q in requested.items() if key not in indexed]
            receipt = self._reused_questions(reused)
            if not new:
                return _ok(
                    {"duplicate": True, "existing": receipt, "diff": {"new_questions": [], "missing_questions": []}},
                    warnings=["duplicate_material: 沿用已有题目记录"],
                )
            if source is None:
                source = self.store.insert_source(
                    student_id, batch["source"]["source_type"], host, batch["source"]["source_ref"],
                    content_hash, batch["source"].get("page_count"), captured_at, now,
                )
            batch_id = str(uuid.uuid4())
            expires_at = clock.iso(clock.utcnow() + timedelta(hours=ttl_hours))
            inserted = [self.store.insert_candidate(batch_id, student_id, source["id"], q, expires_at) for q in new]
            self.store.log_event(
                "candidates_ingested", {"student_id": student_id, "batch_id": batch_id, "count": len(inserted)}
            )
            return _ok({
                "duplicate": False, "batch_id": batch_id, "source_id": source["id"],
                "candidate_count": len(inserted), "expires_at": expires_at,
                "pending": [self._pending_view(c) for c in inserted] + receipt["pending"],
                "existing": receipt,
            }, warnings=warnings or None)

    def _reused_questions(self, candidates: list[dict]) -> dict:
        confirmed_statuses = (CandidateStatus.CONFIRMED.value, CandidateStatus.ANALYZED.value)
        pending = [c for c in candidates if c["status"] == CandidateStatus.NEEDS_CONFIRMATION.value]
        confirmed = [c for c in candidates if c["status"] in confirmed_statuses]
        return {
            "batch_id": candidates[0]["batch_id"] if len({c["batch_id"] for c in candidates}) == 1 else None,
            "source_id": candidates[0]["source_id"] if len({c["source_id"] for c in candidates}) == 1 else None,
            "pending_count": len(pending), "confirmed_count": len(confirmed),
            "pending": [self._pending_view(c) for c in pending],
            "confirmed": [{"candidate_id": c["id"], "attempt_id": c["attempt_id"],
                           "source_locator": c["source_locator"]} for c in confirmed],
            "rejected_count": sum(c["status"] == CandidateStatus.REJECTED.value for c in candidates),
        }

    def _pending_view(self, candidate: dict) -> dict:
        payload = candidate["payload"]
        subject = (payload.get("subject") or {}).get("value")
        extraction_confidence = payload.get("extraction_confidence")
        attention_fields = list(payload.get("uncertain_fields") or [])
        if not subject:
            attention_fields.append("subject")
        reasons = payload.get("error_reason_candidates") or []
        fields = _supplement_fields(payload)
        return {
            "candidate_id": candidate["id"],
            "batch_id": candidate["batch_id"],
            "source_locator": candidate["source_locator"],
            "subject": subject,
            "grade": (payload.get("grade") or {}).get("value"),
            "question_text": payload.get("question_text"),
            "student_answer": payload.get("student_answer"),
            "correct_answer": payload.get("correct_answer"),
            "is_wrong": payload.get("is_wrong"),
            "knowledge_candidates": [k.get("label") for k in payload.get("knowledge_candidates") or []],
            "error_reason": reasons[0].get("code") if reasons else None,
            "extraction_confidence": extraction_confidence,
            "needs_confirmation": payload.get("needs_confirmation", True),
            "attention": bool(
                attention_fields
                or payload.get("needs_confirmation")
                or (extraction_confidence is not None and extraction_confidence < LOW_CONFIDENCE_THRESHOLD)
            ),
            "attention_fields": attention_fields,
            "required_text_fields": fields,
            "supplement_prompt": _supplement_prompt(fields) if fields else None,
        }

    @_envelope
    def list_pending(self, student_id: str) -> dict:
        _require_student(self.store, student_id)
        expired = self._expire_now()
        pending = self.store.pending_candidates(student_id)
        return _ok(
            {
                "student_id": student_id,
                "expired_now": expired,
                "pending": [self._pending_view(c) for c in pending],
            },
            warnings=["已自动过期一批未确认候选，未进入学习画像"] if expired else None,
        )

    @_envelope
    @_idempotent_write
    def confirm_questions(
        self, student_id: str, items: list[dict], idempotency_key: str | None = None
    ) -> dict:
        _require_student(self.store, student_id)
        self._expire_now()
        if not isinstance(items, list) or not items:
            raise GoodStudentError("invalid_argument", "items 必须为非空数组")

        applied: list[dict] = []
        failed: list[dict] = []
        plan: list[dict] = []

        def fail(index: int, code: str, message: str) -> None:
            failed.append({"index": index, "code": code, "message": message})

        for index, item in enumerate(items):
            if not isinstance(item, dict) or not isinstance(item.get("candidate_id"), str) or not item["candidate_id"]:
                fail(index, "invalid_argument", f"items[{index}] 缺少 candidate_id")
                continue
            action = item.get("action", "confirm")
            if action not in ("confirm", "reject"):
                fail(index, "invalid_argument", f"items[{index}].action 必须为 confirm 或 reject")
                continue
            candidate = self.store.get_candidate(item["candidate_id"])
            if not candidate or candidate["student_id"] != student_id:
                fail(index, "not_found", f"候选不存在：{item['candidate_id']}")
                continue
            if candidate["status"] == CandidateStatus.EXPIRED.value:
                fail(index, "candidate_expired", f"候选已过期（24 小时未确认）：{item['candidate_id']}")
                continue
            if candidate["status"] != CandidateStatus.NEEDS_CONFIRMATION.value:
                fail(index, "invalid_state", f"候选当前状态为 {candidate['status']}，不能确认")
                continue

            raw_edits = item.get("edits")
            if raw_edits is not None and not isinstance(raw_edits, dict):
                fail(index, "invalid_argument", f"items[{index}].edits 必须为对象")
                continue
            edits = raw_edits or {}
            unknown = sorted(set(edits) - CONFIRM_EDIT_FIELDS)
            if unknown:
                fail(index, "invalid_argument", f"不允许的编辑字段：{unknown}")
                continue

            # 编辑字段类型校验（M3）：宿主模型可能按候选 payload 的 {value,confidence} 结构
            # 传 subject/grade 等，直接写 SQLite 会得到误导性的 persistence_error。
            bad_type = [
                f
                for f in ("subject", "grade", "question_text", "student_answer", "correct_answer")
                if f in edits and edits[f] is not None and not isinstance(edits[f], str)
            ]
            if bad_type:
                fail(index, "invalid_argument", f"edits.{bad_type[0]} 必须为字符串或 null")
                continue

            if action == "reject":
                plan.append({"kind": "reject", "index": index, "candidate": candidate})
                continue

            payload = candidate["payload"]
            missing = [field for field in _supplement_fields(payload) if not _supplied_supplement(field, edits)]
            if missing:
                legacy_missing_subject = missing == ["subject"] and not payload.get("subject")
                code = "subject_missing" if legacy_missing_subject else "needs_supplement"
                failed.append({"index": index, "code": code, "fields": missing, "message": _supplement_prompt(missing)})
                continue
            if isinstance(edits.get("question_text"), str) and not edits["question_text"].strip():
                fail(index, "invalid_argument", "请在 edits.question_text 填入可读题干")
                continue
            subject = edits.get("subject") or (payload.get("subject") or {}).get("value")
            if not subject:
                fail(index, "subject_missing", "缺少科目且未在 edits.subject 补充，无法确认")
                continue
            error_reason = edits.get("error_reason") or next(
                (r.get("code") for r in payload.get("error_reason_candidates") or []), "unknown"
            )
            if not isinstance(error_reason, str) or error_reason not in ERROR_REASON_LABELS:
                fail(index, "invalid_argument", f"未知错因代码：{error_reason}")
                continue
            correction_status = edits.get("correction_status", "uncorrected")
            if not isinstance(correction_status, str) or correction_status not in CORRECTION_STATUSES:
                fail(index, "invalid_argument", f"correction_status 必须为 {sorted(CORRECTION_STATUSES)}")
                continue
            source = self.store.get_source(candidate["source_id"])
            attempted_at = edits.get("attempted_at") or (source or {}).get("captured_at") or clock.iso()
            try:
                attempted_at = clock.to_utc_iso(attempted_at)
            except (ValueError, TypeError) as exc:
                fail(index, "invalid_argument", f"attempted_at 不是合法时间：{exc}")
                continue
            if edits.get("knowledge_labels") is not None:
                labels = edits["knowledge_labels"]
                if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
                    fail(index, "invalid_argument", "knowledge_labels 必须为非空字符串数组")
                    continue
            else:
                labels = [k["label"] for k in payload.get("knowledge_candidates") or []]

            is_wrong = edits.get("is_wrong")
            if is_wrong is None:
                is_wrong = payload.get("is_wrong", True)
            if not isinstance(is_wrong, bool):
                fail(index, "invalid_argument", "is_wrong 必须为布尔值")
                continue

            plan.append(
                {
                    "kind": "confirm",
                    "index": index,
                    "candidate": candidate,
                    "attempt": {
                        "student_id": student_id,
                        "source_id": candidate["source_id"],
                        "candidate_id": candidate["id"],
                        "subject_id": subject,
                        "grade": edits.get("grade") or (payload.get("grade") or {}).get("value"),
                        "question_text": edits.get("question_text") or payload.get("question_text", ""),
                        "student_answer": edits.get("student_answer", payload.get("student_answer")),
                        "correct_answer": edits.get("correct_answer", payload.get("correct_answer")),
                        "is_correct": int(not is_wrong),
                        "error_reason": error_reason,
                        "correction_status": correction_status,
                        "attempted_at": attempted_at,
                        "confirmed_at": clock.iso(),
                        "confirmed_by": "user",
                    },
                    "labels": labels,
                    "kc_source": "user_confirmed" if edits.get("knowledge_labels") is not None else "model_suggested",
                }
            )

        with self.store.tx():
            now = clock.iso()
            for step in plan:
                candidate_id = step["candidate"]["id"]
                index = step["index"]
                # 计划构建与事务应用之间存在并发窗口（WAL 下快照读可能过期），
                # 状态推进必须用条件 UPDATE 兜底：只有一个事务能赢得确认/拒绝。
                if step["kind"] == "reject":
                    won = self.store.transition_candidate(candidate_id, CandidateStatus.REJECTED, now)
                else:
                    won = self.store.transition_candidate(candidate_id, CandidateStatus.CONFIRMED, now)
                if not won:
                    failed.append(self._classify_transition_failure(candidate_id, index, now))
                    continue
                if step["kind"] == "reject":
                    applied.append({"candidate_id": candidate_id, "action": "rejected"})
                    continue
                attempt = self.store.insert_attempt(step["attempt"])
                for label in step["labels"]:
                    kc, _created = self.store.resolve_kc(attempt["subject_id"], label)
                    self.store.insert_attempt_kc(attempt["id"], kc["id"], step["kc_source"])
                entry = {
                    "candidate_id": candidate_id,
                    "action": "confirmed",
                    "attempt_id": attempt["id"],
                }
                if not step["labels"]:
                    entry["warnings"] = ["未关联知识点，请补充 edits.knowledge_labels 后才能进入分析"]
                applied.append(entry)
            self.store.log_event(
                "questions_confirmed",
                {"student_id": student_id, "applied": len(applied), "failed": len(failed)},
            )
            resp = _ok({"applied": applied, "failed": failed})
            return resp

    @_envelope
    def review_questions(
        self, student_id: str, attempt_id: str | None = None, search: str = "", limit: int = 5
    ) -> dict:
        """按记录编号或题干原文找回已确认错题，生成按该题错因设计的原题练习。"""
        _require_student(self.store, student_id)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
            raise GoodStudentError("invalid_argument", "limit 必须为 1 至 20 的整数")
        if not isinstance(search, str) or len(search) > 500:
            raise GoodStudentError("invalid_argument", "search 必须为 500 字以内的题干片段")
        matches = self.store.find_wrong_attempts(student_id, attempt_id, search.strip(), limit + 1)
        if attempt_id and not matches:
            raise GoodStudentError("not_found", "未在当前学生的已确认错题中找到该记录")
        return _ok({"questions": [recommendations.practice_for_attempt(a) for a in matches[:limit]],
                    "has_more": len(matches) > limit})

    def _classify_transition_failure(self, candidate_id: str, index: int, now: str) -> dict:
        """条件状态推进失败后重读现状，给出可操作的失败原因。"""
        fresh = self.store.get_candidate(candidate_id)
        if fresh is None:
            return {"index": index, "code": "not_found", "message": f"候选不存在：{candidate_id}"}
        if fresh["status"] == CandidateStatus.EXPIRED.value or fresh["expires_at"] <= now:
            return {
                "index": index,
                "code": "candidate_expired",
                "message": f"候选已过期（未在有效期内确认）：{candidate_id}",
            }
        return {
            "index": index,
            "code": "invalid_state",
            "message": f"候选当前状态为 {fresh['status']}，不能确认",
        }

    @_envelope
    def analyze(self, student_id: str, persist_snapshot: bool = True, now: str | None = None) -> dict:
        _require_student(self.store, student_id)
        self._expire_now()
        result, warnings = analysis.analyze_student(self.store, student_id, _normalized_now(now))
        with self.store.tx():
            self.store.mark_candidates_analyzed(student_id)
            if persist_snapshot:
                self.store.replace_snapshots(student_id, analysis.snapshot_rows(student_id, result))
            self.store.log_event(
                "analysis_generated",
                {"student_id": student_id, "weaknesses": result["summary"]["total_weaknesses"]},
            )
        return _ok(result, warnings=warnings or None)

    @_envelope
    @_idempotent_write
    def create_plan(self, student_id: str, idempotency_key: str | None = None, now: str | None = None) -> dict:
        _require_student(self.store, student_id)
        result, _ = analysis.analyze_student(self.store, student_id, _normalized_now(now))
        reason_by_kc = self._dominant_reasons(student_id)

        actions, skipped = recommendations.build_actions(result, reason_by_kc, now=now)
        with self.store.tx():
            rows = [
                self.store.insert_action(
                    {
                        "student_id": student_id,
                        "kc_id": action.pop("kc_id"),
                        "error_reason": action["error_reason"],
                        "why": action["why"],
                        "action": action["action"],
                        "duration_minutes": action["duration_minutes"],
                        "question_count": action["question_count"],
                        "due_date": action["due_date"],
                        "acceptance_criteria": action["acceptance_criteria"],
                        "next_step_if_fail": action["next_step_if_fail"],
                        "reassessment_method": action["reassessment_method"],
                        "review_schedule": action.get("review_schedule", []),
                        "status": "active",
                    }
                )
                for action in actions
            ]
            self.store.log_event("plan_created", {"student_id": student_id, "actions": len(rows)})
            resp = _ok(
                {
                    "actions": [
                        {**a, "kc_id": r["kc_id"], "id": r["id"], "status": r["status"]}
                        for a, r in zip(actions, rows, strict=False)
                    ],
                    "skipped": skipped,
                }
            )
            return resp

    def _dominant_reasons(self, student_id: str) -> dict[str, str]:
        counts: dict[str, dict[str, int]] = {}
        links_by_attempt: dict[str, list[dict]] = {}
        for link in self.store.attempt_kc_rows(student_id):
            links_by_attempt.setdefault(link["attempt_id"], []).append(link)
        for attempt in self.store.attempts_for_student(student_id):
            if attempt["is_correct"] or attempt["error_reason"] == "unknown":
                continue
            for link in links_by_attempt.get(attempt["id"], []):
                reasons = counts.setdefault(link["kc_id"], {})
                reasons[attempt["error_reason"]] = reasons.get(attempt["error_reason"], 0) + 1
        return {
            kc_id: max(reasons.items(), key=lambda kv: kv[1])[0] for kc_id, reasons in counts.items()
        }

    @_envelope
    @_idempotent_write
    def record_reassessment(
        self,
        student_id: str,
        kc_id: str,
        correct_count: int,
        total_count: int,
        is_new_variant: bool = True,
        no_hints: bool = True,
        action_id: str | None = None,
        time_seconds: int | None = None,
        self_reported_confidence: float | None = None,
        completed_at: str | None = None,
        idempotency_key: str | None = None,
        now: str | None = None,
    ) -> dict:
        _require_student(self.store, student_id)
        if type(correct_count) is not int or type(total_count) is not int or total_count < 1:
            raise GoodStudentError("invalid_argument", "correct_count/total_count 必须为整数且 total_count ≥ 1")
        if not isinstance(is_new_variant, bool) or not isinstance(no_hints, bool):
            raise GoodStudentError("invalid_argument", "is_new_variant/no_hints 必须为布尔值")
        if not 0 <= correct_count <= total_count:
            raise GoodStudentError("invalid_argument", "correct_count 必须在 0 与 total_count 之间")
        if self_reported_confidence is not None and (
            not isinstance(self_reported_confidence, (int, float))
            or isinstance(self_reported_confidence, bool)  # bool 是 int 子类，须排除
            or not 0 <= self_reported_confidence <= 1
        ):
            raise GoodStudentError("invalid_argument", "self_reported_confidence 必须为 0-1 之间的数字")
        if not any(link["kc_id"] == kc_id for link in self.store.attempt_kc_rows(student_id)):
            raise GoodStudentError("not_found", f"知识点 {kc_id} 未出现在该学生的已确认作答中")
        if time_seconds is not None and (
            not isinstance(time_seconds, int) or isinstance(time_seconds, bool) or time_seconds < 0
        ):
            raise GoodStudentError("invalid_argument", "time_seconds 必须为非负整数")
        if action_id is not None:
            action = self.store.get_action(action_id)
            if not action or action["student_id"] != student_id:
                raise GoodStudentError("not_found", f"学习动作不存在：{action_id}")
            if action["kc_id"] != kc_id:
                raise GoodStudentError("invalid_argument", "学习动作与复测知识点不一致")
        try:
            analysis_now = _normalized_now(now)
            completed = clock.to_utc_iso(completed_at) if completed_at is not None else analysis_now
        except (TypeError, ValueError) as exc:
            raise GoodStudentError("invalid_argument", f"completed_at 不是合法时间：{exc}") from exc

        with self.store.tx():
            reassessment = self.store.insert_reassessment(
                {
                    "student_id": student_id,
                    "kc_id": kc_id,
                    "action_id": action_id,
                    "is_new_variant": int(is_new_variant),
                    "no_hints": int(no_hints),
                    "correct_count": correct_count,
                    "total_count": total_count,
                    "accuracy": round(correct_count / total_count, 3),
                    "time_seconds": time_seconds,
                    "self_reported_confidence": self_reported_confidence,
                    "completed_at": completed,
                }
            )
            self.store.log_event(
                "reassessment_recorded", {"student_id": student_id, "kc_id": kc_id}
            )
            result, _ = analysis.analyze_student(self.store, student_id, analysis_now)
            self.store.replace_snapshots(student_id, analysis.snapshot_rows(student_id, result))
        weakness = next(
            (
                w
                for w in result["weaknesses"]
                if w["knowledge_component"]["id"] == kc_id
            ),
            None,
        )
        resp = _ok(
            {
                "reassessment": {
                    "id": reassessment["id"],
                    "kc_id": kc_id,
                    "action_id": action_id,
                    "correct_count": correct_count,
                    "total_count": total_count,
                    "accuracy": reassessment["accuracy"],
                    "is_new_variant": is_new_variant,
                    "no_hints": no_hints,
                    "completed_at": completed,
                },
                "passed": correct_count / total_count >= PASS_ACCURACY_THRESHOLD,
                "updated_weakness": weakness,
            }
        )
        return resp

    @_envelope
    def weekly_brief(self, student_id: str, now: str | None = None) -> dict:
        """每周家长简报（只读）：本周新增错题、薄弱点状态、待办动作、到期复习与复测完成情况。"""
        student = _require_student(self.store, student_id)
        self._expire_now()
        now = _normalized_now(now)
        week_ago = clock.add_days(now, -7)
        next_week = clock.add_days(now, 7)

        attempts = [
            a for a in self.store.attempts_for_student(student_id)
            if week_ago <= a["attempted_at"] <= now
        ]
        links = self.store.attempt_kc_rows(student_id)
        kc_name = {link["kc_id"]: link["canonical_name"] for link in links}
        new_wrong_by_subject: dict[str, int] = {}
        for attempt in attempts:
            if not attempt["is_correct"]:
                new_wrong_by_subject[attempt["subject_id"]] = (
                    new_wrong_by_subject.get(attempt["subject_id"], 0) + 1
                )

        result, warnings = analysis.analyze_student(self.store, student_id, now)
        weakness_brief = [
            {
                "kc_name": w["knowledge_component"]["canonical_name"],
                "subject_id": w["knowledge_component"]["subject_id"],
                "status": w["status"],
                "confidence_level": w["confidence_level"],
                "evidence_count": w["evidence_count"],
                "prerequisite_hints": [
                    h for h in w["prerequisite_hints"]
                    if h["status_hint"] == "prerequisite_also_weak"
                ],
            }
            for w in result["weaknesses"]
        ]

        all_actions = self.store.actions_for_student(student_id)
        active_actions = [
            {
                "id": a["id"],
                "kc_name": kc_name.get(a["kc_id"]),
                "action": a["action"],
                "due_date": a["due_date"],
                "overdue": bool(a["due_date"] and a["due_date"] < now),
            }
            for a in all_actions
            if a["status"] == "active"
        ]

        reviews_due = [
            {
                "kc_name": kc_name.get(s["kc_id"]),
                "status": s["status"],
                "next_review_at": s["next_review_at"],
            }
            for s in self.store.current_snapshots(student_id)
            if s["next_review_at"] and s["next_review_at"] <= next_week
        ]
        for action in all_actions:
            if action["status"] != "active":
                continue
            for scheduled_at in action["review_schedule"]:
                if now <= scheduled_at <= next_week:
                    reviews_due.append(
                        {
                            "kc_name": kc_name.get(action["kc_id"]),
                            "status": "scheduled_review",
                            "next_review_at": scheduled_at,
                        }
                    )

        week_reassessments = [
            r for r in self.store.reassessments_for_student(student_id)
            if week_ago <= r["completed_at"] <= now
        ]
        week_scores = [
            r for r in self.store.score_records_for_student(student_id)
            if week_ago <= r["assessed_at"] <= now
        ]

        with self.store.tx():
            self.store.log_event("weekly_brief_generated", {"student_id": student_id})
        return _ok(
            {
                "student_id": student_id,
                "display_name": student["display_name"],
                "window": {"from": week_ago, "to": now},
                "new_wrong_count": sum(new_wrong_by_subject.values()),
                "new_wrong_by_subject": new_wrong_by_subject,
                "weakness_summary": result["summary"],
                "weaknesses": weakness_brief,
                "active_actions": active_actions,
                "reviews_due_next_7d": reviews_due,
                "reassessments_this_week": {
                    "count": len(week_reassessments),
                    "passed": sum(
                        1 for r in week_reassessments
                        if r["total_count"] and r["correct_count"] / r["total_count"]
                        >= PASS_ACCURACY_THRESHOLD
                    ),
                },
                "scores_this_week": len(week_scores),
                "note": "错题本只反映错误集中度，不代表掌握率；状态提升以新变式无提示复测为准",
            },
            warnings=warnings or None,
        )

    @_envelope
    def export_student(self, student_id: str) -> dict:
        student = _require_student(self.store, student_id)
        attempts = self.store.attempts_for_student(student_id)
        links = self.store.attempt_kc_rows(student_id)
        links_by_attempt: dict[str, list[dict]] = {}
        for link in links:
            links_by_attempt.setdefault(link["attempt_id"], []).append(
                {"kc_id": link["kc_id"], "canonical_name": link["canonical_name"]}
            )
        kc_ids = {link["kc_id"] for link in links}
        with self.store.tx():
            self.store.log_event("student_exported", {"student_id": student_id})
        return _ok(
            {
                "student_id": student_id,
                "exported_at": clock.iso(),
                "format_version": 1,
                "student": {
                    "id": student["id"],
                    "display_name": student["display_name"],
                    "grade": student["grade"],
                    "active_subjects": json.loads(student["active_subjects"]),
                    "goals": json.loads(student["goals"]),
                    "created_at": student["created_at"],
                },
                "sources": [
                    {
                        k: s[k]
                        for k in (
                            "id",
                            "source_type",
                            "host",
                            "source_ref",
                            "content_hash",
                            "captured_at",
                        )
                    }
                    for s in self.store.sources_for_student(student_id)
                ],
                "attempts": [
                    {
                        k: a[k]
                        for k in (
                            "id",
                            "subject_id",
                            "grade",
                            "question_text",
                            "student_answer",
                            "correct_answer",
                            "is_correct",
                            "error_reason",
                            "correction_status",
                            "attempted_at",
                            "confirmed_at",
                        )
                    }
                    | {"knowledge_components": links_by_attempt.get(a["id"], [])}
                    for a in attempts
                ],
                "knowledge_component_ids": sorted(kc_ids),
                "snapshots": self.store.current_snapshots(student_id),
                "learning_actions": self.store.actions_for_student(student_id),
                "reassessments": self.store.reassessments_for_student(student_id),
                "score_records": self.store.score_records_for_student(student_id),
            }
        )

    @_envelope
    @_idempotent_write
    def delete_student(
        self, student_id: str, confirm_phrase: str | None = None, idempotency_key: str | None = None
    ) -> dict:
        student = _require_student(self.store, student_id)

        if confirm_phrase is None:
            counts = self.store.student_row_counts(student_id)
            return _ok(
                {
                    "confirmation_required": True,
                    "scope": {"display_name": student["display_name"], "will_delete": counts},
                    "how_to_confirm": (
                        "再次调用本工具并传入 confirm_phrase=学生显示名（"
                        f"{student['display_name']}）才会执行删除"
                    ),
                },
                warnings=["confirmation_required: 尚未删除任何数据"],
            )
        if confirm_phrase != student["display_name"]:
            raise GoodStudentError(
                "confirm_phrase_mismatch",
                "confirm_phrase 与学生显示名不一致，已拒绝删除（数据未变动）",
            )

        with self.store.tx():
            removed = self.store.delete_student(student_id)
        resp = _ok({"deleted": True, "student_id": student_id, "removed": removed})
        return resp

    @_envelope
    def migrate_legacy(self, legacy_path: str | Path, dry_run: bool = False) -> dict:
        """只读迁移旧 student-companion-agent 数据（设计 §22），返回迁移摘要。"""
        summary = legacy_migrator.run(self.store, Path(legacy_path), dry_run=dry_run)
        return _ok(summary, warnings=summary["warnings"] or None)

    @_envelope
    def doctor(self) -> dict:
        checks = self.store.doctor_checks()
        for name in validation.SCHEMA_FILES:
            try:
                validation.load_schema(name)
                checks.append({"check": f"schema:{name}", "ok": True, "detail": "loaded"})
            except (OSError, json.JSONDecodeError) as exc:
                checks.append({"check": f"schema:{name}", "ok": False, "detail": str(exc)})
        try:
            packs = knowledge.load_packs()
            checks.append(
                {"check": "knowledge_packs", "ok": True, "detail": f"{len(packs)} packs loaded"}
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            checks.append({"check": "knowledge_packs", "ok": False, "detail": str(exc)})
        return _ok({"ok": all(c["ok"] for c in checks), "checks": checks})
