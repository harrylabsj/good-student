from copy import deepcopy

from conftest import make_batch, make_question, make_student


def test_unclear_fields_are_filled_together_on_the_same_candidate(service):
    sid = make_student(service)
    question = make_question()
    question.update(question_text=None, student_answer=None, uncertain_fields=["question_text", "student_answer"])
    candidate = service.ingest_candidates(sid, make_batch([question]))["data"]["pending"][0]
    assert candidate["required_text_fields"] == ["question_text", "student_answer"]
    assert "题干" in candidate["supplement_prompt"] and "原作答" in candidate["supplement_prompt"]
    item = {"candidate_id": candidate["candidate_id"], "action": "confirm"}
    blocked = service.confirm_questions(sid, [item])["data"]["failed"][0]
    assert blocked["fields"] == candidate["required_text_fields"]
    assert service.review_questions(sid)["data"]["questions"] == []
    item["edits"] = {"question_text": "计算 1/3 + 1/6", "student_answer": None}
    saved = service.confirm_questions(sid, [item])["data"]["applied"][0]
    returned = service.review_questions(sid, attempt_id=saved["attempt_id"])["data"]["questions"]
    assert len(returned) == 1 and returned[0]["question_text"] == "计算 1/3 + 1/6"
    assert "概念" in returned[0]["practice"]["instruction"]
    assert returned[0]["practice"]["is_new_variant"] is False
    corrected = deepcopy(question)
    corrected.update(item["edits"], uncertain_fields=[])
    receipt = service.ingest_candidates(sid, make_batch([corrected]))["data"]
    assert receipt["duplicate"] and receipt["existing"]["confirmed"][0]["attempt_id"] == saved["attempt_id"]


def test_retry_with_changed_confidence_and_extra_question_reuses_only_original_attempt(service):
    sid = make_student(service)
    first = make_question()
    pending = service.ingest_candidates(sid, make_batch([first]))["data"]["pending"][0]
    saved = service.confirm_questions(sid, [{"candidate_id": pending["candidate_id"]}])["data"]["applied"][0]
    retried = deepcopy(first)
    retried["extraction_confidence"] = 0.84
    retried["knowledge_candidates"][0]["confidence"] = 0.82
    partial = make_batch([retried, make_question(locator="p1-q2", reason="calculation")])
    new = service.ingest_candidates(sid, partial)["data"]
    assert new["candidate_count"] == 1
    assert new["existing"]["confirmed"][0]["attempt_id"] == saved["attempt_id"]
    q2 = new["pending"][0]["candidate_id"]
    service.confirm_questions(sid, [{"candidate_id": q2}])
    both = service.ingest_candidates(sid, partial)["data"]
    assert both["duplicate"] and both["existing"]["confirmed_count"] == 2
    assert len(service.store.attempts_for_student(sid)) == 2
    reviews = service.review_questions(sid, search="p1-q2")["data"]["questions"]
    assert len(reviews) == 1 and "验" in reviews[0]["practice"]["instruction"]
    other = make_student(service, name="另一个学生")
    assert service.review_questions(other, attempt_id=saved["attempt_id"])["error"]["code"] == "not_found"


def test_similar_extractions_with_distinct_evidence_should_remain_separate(service):
    sid = make_student(service)
    q = make_question()
    first = service.ingest_candidates(sid, make_batch([q], source_ref="照片 A"))["data"]["pending"][0]
    assert not service.ingest_candidates(sid, make_batch([q], source_ref="照片 B"))["data"]["duplicate"]
    different = deepcopy(q)
    different["extraction_confidence"] = 0.88
    different["student_answer"] = "5/10"
    assert not service.ingest_candidates(sid, make_batch([different], source_ref="照片 A"))["data"]["duplicate"]
    assert len(service.list_pending(sid)["data"]["pending"]) == 3
    other = make_student(service, name="同名资料的另一学生")
    copy = service.ingest_candidates(other, make_batch([q], source_ref="照片 A"))["data"]["pending"][0]
    assert copy["candidate_id"] != first["candidate_id"]
    later = service.ingest_candidates(sid, make_batch([q], source_ref="照片 A"), captured_at="2026-11-30T09:00:00Z")
    assert later["ok"] and not later["data"]["duplicate"]
    same_time = service.ingest_candidates(
        sid, make_batch([q], source_ref="照片 A"), captured_at="2026-11-30T17:00:00+08:00"
    )
    assert same_time["ok"] and same_time["data"]["duplicate"]


def test_concurrent_reextraction_of_one_attachment_keeps_one_candidate(service):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    sid = make_student(service)
    start = Barrier(2)

    def submit(confidence):
        q = make_question()
        q["extraction_confidence"] = confidence
        start.wait(timeout=5)
        return service.ingest_candidates(sid, make_batch([q]))["data"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(submit, [0.9, 0.95]))
    assert sorted(r["duplicate"] for r in replies) == [False, True]
    assert len(service.list_pending(sid)["data"]["pending"]) == 1


def test_transcribed_answer_preserves_spelling_signs_and_units_through_review(service):
    sid = make_student(service)
    q = make_question(text="Copy the label 'weight' and write the measured change in kg.")
    q.update(student_answer="weigth: -03.50 kG", correct_answer="weight: -3.50 kg")
    p = service.ingest_candidates(sid, make_batch([q]))["data"]["pending"][0]
    assert p["student_answer"] == q["student_answer"]
    aid = service.confirm_questions(sid, [{"candidate_id": p["candidate_id"]}])["data"]["applied"][0]["attempt_id"]
    result = service.review_questions(sid, attempt_id=aid)["data"]["questions"][0]
    assert "上次的作答：" + q["student_answer"] in result["practice"]["instruction"]
    assert q["correct_answer"] not in result["practice"]["instruction"]
