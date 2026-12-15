"""B-113 야간 변환 점검 — 실패 세부 코드 · HWP 제외 집계 · 부분 변환 PDF 의 Vision 소급 계획.

운영(2026-12-15 회차): 50건 중 15 성공·35 실패, `conversion_failed` 18건의 원인을 알 수 없었고,
HWP 가 실패로 세졌다. 부분 변환 PDF 는 재점검 어디에도 들어가지 않았다. 합성 staging 만 쓴다.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from tybot import conversion_policy
from tybot import conversion_queue as queue
from tybot import conversion_recheck as recheck
from tybot.archive import convert, external_convert
from tybot.archive.convert import ConvertError, converter_version

SHA = "a" * 64


@pytest.fixture(autouse=True)
def _policy():
    conversion_policy.set_override(conversion_policy.from_db(["A0RHWP00001"], recheck_limit=50))
    yield
    conversion_policy.set_override(None)


def _staged(tmp_path, file_id, *, filetype="pdf", status="converted", state="succeeded",
            version="", error_code="", retryable=False, original=b"raw", **extra) -> Path:
    d = tmp_path / "staging" / "workspaces" / "pilot" / "channels" / "C1" / "attachments" / file_id
    d.mkdir(parents=True, exist_ok=True)
    obj = d / f"original.{filetype}"
    if original is not None:
        obj.write_bytes(original)
    meta = {
        "name": f"합성문서{file_id}.{filetype}",
        "filetype": filetype,
        "status": status,
        "conversion_state": state,
        "error_code": error_code,
        "retryable": retryable,
        "sha256": SHA,
        "converter_version": version,
        "object_path": str(obj) if original is not None else None,
        "original_state": "retained" if original is not None else "not_collected",
        "staged_at": "2026-11-10T00:00:00+00:00",
        **extra,
    }
    path = d / "metadata.json"
    path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return path


# --- (a) 실패 세부 코드 ----------------------------------------------------------------------


def _encrypted_pdf() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("pw")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("filetype", "data", "detail"),
    [
        ("pdf", b"%PDF-1.4 not really a pdf", "pdf_unreadable"),
        ("pdf", b"", "empty_file"),
        ("nope", b"x", "unsupported_type"),
        ("hwp", b"x", "hwp_excluded"),
    ],
)
def test_convert_errors_carry_a_fixed_detail_code(monkeypatch, filetype, data, detail):
    monkeypatch.delenv("TYBOT_CONVERT_SPOOL", raising=False)
    with pytest.raises(ConvertError) as caught:
        convert.convert(filetype, data)
    assert external_convert.failure_detail(caught.value) == detail
    assert detail in external_convert.DETAIL_CODES


def test_encrypted_pdf_detail(monkeypatch):
    monkeypatch.delenv("TYBOT_CONVERT_SPOOL", raising=False)
    with pytest.raises(ConvertError) as caught:
        convert.convert("pdf", _encrypted_pdf())
    assert external_convert.failure_detail(caught.value) == "pdf_encrypted"


@pytest.mark.parametrize(
    ("code", "detail"),
    [
        ("converter_timeout", "tool_timeout"),
        ("converter_crashed", "tool_crashed"),
        ("converter_start_failed", "tool_start_failed"),
        ("worker_unavailable", "worker_unavailable"),
        ("conversion_failed", "unclassified"),
    ],
)
def test_wrapped_converter_errors_keep_their_detail(code, detail):
    try:
        try:
            raise external_convert.ExternalConversionError("x", code=code)
        except external_convert.ExternalConversionError as inner:
            raise ConvertError("wrapped") from inner
    except ConvertError as exc:
        assert external_convert.failure_detail(exc) == detail
        # 큐 코드(재시도 정책의 열쇠)는 그대로다.
        assert external_convert.failure_details(exc)[0] == code


def test_worker_payload_carries_only_a_fixed_detail(tmp_path):
    from tybot.archive import conversion_worker as worker

    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    key = "0" * 32
    (tmp_path / "in" / f"{key}.bin").write_bytes(b"%PDF-1.4 broken")
    manifest = tmp_path / "in" / f"{key}.json"
    manifest.write_text(json.dumps({"suffix": "pdf", "expires": 9e12}), encoding="utf-8")

    assert worker.process_one(tmp_path, manifest)

    payload = json.loads((tmp_path / "out" / f"{key}.json").read_text(encoding="utf-8"))
    assert payload == {"status": "failed", "code": "conversion_failed", "detail": "pdf_unreadable"}


def test_reconvert_records_the_detail_without_changing_the_queue_code(tmp_path):
    import drain_conversion_queue as drain

    meta = _staged(tmp_path, "F0BROKEN01", original=b"%PDF-1.4 broken")

    ok, code, retryable = drain.reconvert(meta)

    saved = json.loads(meta.read_text(encoding="utf-8"))
    assert (ok, code, retryable) == (False, "conversion_failed", False)
    assert saved["error_code"] == "conversion_failed"
    assert saved["error_detail"] == "pdf_unreadable"


def test_failure_breakdown_separates_recorded_and_inferred(tmp_path):
    _staged(tmp_path, "F0REC00001", status="download_or_extract_failed", state="failed",
            error_code="conversion_failed", error_detail="pdf_encrypted")
    _staged(tmp_path, "F0OLD00001", status="download_or_extract_failed", state="failed",
            error_code="conversion_failed", error="스캔 PDF OCR 실패: 어느 쪽에서도 본문을 얻지 못했다")
    _staged(tmp_path, "F0OTHER001", status="download_or_extract_failed", state="failed",
            error_code="converter_timeout")

    got = recheck.failure_breakdown(tmp_path / "archive")

    assert got["recorded"] == {"pdf_encrypted": 1}
    assert got["inferred"] == {"no_text_extracted": 1}
    assert {f["file_id"] for f in got["files"]} == {"F0REC00001", "F0OLD00001"}
    assert "합성문서" not in json.dumps(got, ensure_ascii=False)


# --- (b) HWP 는 실패가 아니라 제외 ----------------------------------------------------------


def _drain_with(monkeypatch, tmp_path, jobs, outcomes):
    import drain_conversion_queue as drain

    failed = []
    monkeypatch.setattr(queue, "reclaim_expired", lambda: 0)
    monkeypatch.setattr(queue, "claim", lambda owner, limit: list(jobs))
    monkeypatch.setattr(queue, "succeed", lambda job_id: None)
    monkeypatch.setattr(
        queue, "fail",
        lambda job_id, *, error_code, retryable: failed.append((job_id, error_code)) or "failed",
    )
    metas = {job.file_id: _staged(tmp_path, job.file_id, filetype=outcomes[job.file_id][0])
             for job in jobs}
    monkeypatch.setattr(drain, "staging_meta", lambda root, job: metas[job.file_id])
    real = drain.reconvert

    def fake_reconvert(path, expected_sha256=""):
        file_id = path.parent.name
        _kind, result = outcomes[file_id]
        if result == "real":
            return real(path, expected_sha256=expected_sha256)
        if result == "partial":
            return True, "", False
        return result

    monkeypatch.setattr(drain, "reconvert", fake_reconvert)
    monkeypatch.setattr(
        drain, "publish_reconversion",
        lambda archive, meta_path, job: (False, "partial_conversion", False)
        if outcomes[job.file_id][1] == "partial" else (True, "", False),
    )
    report = recheck.NightlyReport()
    code = drain.drain(str(tmp_path / "archive"), limit=10, report=report)
    return code, report, failed, metas


def _job(job_id, file_id):
    return queue.Job(id=job_id, workspace="pilot", channel_id="C1", file_id=file_id,
                     original_sha256=SHA, pipeline_version="2", state="leased", attempt_count=1)


def test_hwp_jobs_are_excluded_not_failed_and_metadata_is_untouched(tmp_path, monkeypatch):
    jobs = [_job(1, "F0HWP00001"), _job(2, "F0PDFFAIL1"), _job(3, "F0PDFPART1"), _job(4, "F0PDFOK001")]
    outcomes = {
        "F0HWP00001": ("hwp", "real"),
        "F0PDFFAIL1": ("pdf", (False, "converter_timeout", True)),
        "F0PDFPART1": ("pdf", "partial"),
        "F0PDFOK001": ("pdf", (True, "", False)),
    }
    import drain_conversion_queue as drain

    code, report, failed, metas = _drain_with(monkeypatch, tmp_path, jobs, outcomes)
    hwp_after = json.loads(metas["F0HWP00001"].read_text(encoding="utf-8"))

    assert code == drain.EXIT_FAILED  # 진짜 실패(타임아웃) 1건만
    assert report.failed == 1 and report.excluded_jobs == 1 and report.partial == 1
    assert report.succeeded == 1 and report.processed == 4
    assert report.failed_by_code == {"converter_timeout": 1}
    assert (1, "hwp_not_collected") in failed
    # 옛 HWP 메타데이터는 덮어쓰지 않았다(실패 상태·세부 코드가 생기지 않는다).
    assert hwp_after["status"] == "converted" and hwp_after["error_code"] == ""
    assert "error_detail" not in hwp_after
    assert queue.next_state("hwp_not_collected", True, 1) == queue.FAILED  # 다시 잡지 않는다


def test_old_hwp_successes_and_retryable_failures_are_never_enqueued(tmp_path, monkeypatch):
    import drain_conversion_queue as drain

    added = []
    monkeypatch.setattr(queue, "enqueue", lambda **kw: added.append(kw["file_id"]) or len(added))
    monkeypatch.setattr(drain, "drain", lambda *_a, **_k: drain.EXIT_OK)
    _staged(tmp_path, "F0HWPOLD01", filetype="hwp", version="1")  # 정책 이전 직접 변환 성공본
    _staged(tmp_path, "F0HWPFAIL1", filetype="hwp", status="download_or_extract_failed",
            state="failed", error_code="converter_crashed", retryable=True)
    _staged(tmp_path, "F0HWPXOLD1", filetype="hwpx", version="1")
    _staged(tmp_path, "F0PDFOLD01", filetype="pdf", version="1")

    drain.run_nightly(str(tmp_path / "archive"), apply=True, limit=5)

    saved = recheck.read_report(tmp_path / "archive")
    assert added == ["F0PDFOLD01"]
    assert saved["excluded_hwp"] == 3
    assert saved["outdated_candidates"] == 1 and saved["retry_candidates"] == 0


# --- (c) 부분 변환 PDF → B-80 Vision 소급 계획 ------------------------------------------------


def _partial_pdf(tmp_path, file_id="F0PARTIAL1", **extra):
    fields = {"screen_result": "passed", **extra}
    return _staged(
        tmp_path, file_id, version=converter_version("pdf"), state="partial",
        coverage_unit="page", coverage_total=5, coverage_converted=3,
        missing_units=[2, 4], unverified_units=[5], **fields,
    )


def test_current_partial_pdf_is_not_rechecked_but_planned_for_vision(tmp_path, monkeypatch):
    import drain_conversion_queue as drain

    added = []
    monkeypatch.setattr(queue, "enqueue", lambda **kw: added.append(kw["file_id"]) or 1)
    monkeypatch.setattr(drain, "drain", lambda *_a, **_k: drain.EXIT_OK)
    _partial_pdf(tmp_path)

    drain.run_nightly(str(tmp_path / "archive"), apply=True, limit=5)

    saved = recheck.read_report(tmp_path / "archive")
    # 재점검(로컬 재변환)에는 들어가지 않는다 — 같은 변환기로는 같은 쪽이 다시 빈다.
    assert added == [] and saved["outdated_candidates"] == 0
    handoff = saved["vision_handoff"]
    assert handoff["state"] == recheck.VISION_PLAN_ONLY
    assert handoff["eligible_documents"] == 1 and handoff["eligible_pages"] == 3
    coords = recheck.read_vision_handoff(tmp_path / "archive")
    assert coords == [{"workspace": "pilot", "channel_id": "C1", "file_id": "F0PARTIAL1",
                       "pages": [2, 4, 5]}]
    text = recheck.vision_handoff_path(tmp_path / "archive").read_text(encoding="utf-8")
    assert "합성문서" not in text


def test_nightly_never_calls_the_paid_vision_batch(tmp_path, monkeypatch):
    """비용 배치는 기본 꺼짐: 야간 회차는 계획만 쓴다. 모델 호출·예약 경로를 부르면 실패한다."""
    import drain_conversion_queue as drain

    from tybot.archive import vision_pdf_batch

    for name in ("apply", "run", "dispatch"):
        if hasattr(vision_pdf_batch, name):
            monkeypatch.setattr(vision_pdf_batch, name, lambda *a, **k: pytest.fail("paid call"))
    monkeypatch.setattr(queue, "enqueue", lambda **kw: 1)
    monkeypatch.setattr(drain, "drain", lambda *_a, **_k: drain.EXIT_OK)
    _partial_pdf(tmp_path)

    assert drain.run_nightly(str(tmp_path / "archive"), apply=True, limit=5) == drain.EXIT_OK
    assert recheck.read_report(tmp_path / "archive")["vision_handoff"]["state"] == "plan_only"


def test_vision_backfill_from_nightly_is_a_dry_run_narrowed_to_the_plan(tmp_path, monkeypatch, capsys):
    import vision_pdf_backfill as backfill

    archive = tmp_path / "archive"
    archive.mkdir()
    recheck.write_vision_handoff(archive, [
        {"workspace": "pilot", "channel_id": "C1", "file_id": "F0PARTIAL1", "pages": [2]},
    ], at="2026-12-15T18:20:00+00:00")
    seen = {}
    monkeypatch.setenv("ARCHIVE_DIR", str(archive))
    monkeypatch.setattr("tybot.envfile.load_env_file", lambda *a, **k: None)
    monkeypatch.setattr(
        backfill.batch, "dry_run",
        lambda arch, workspace="", file_ids=(): seen.update(files=list(file_ids)) or {
            "documents": 1, "eligible_documents": 1, "pages": 1, "codes": {}},
    )

    assert backfill.main(["--from-nightly"]) == 0
    assert seen["files"] == ["F0PARTIAL1"]
    assert "dry-run" in capsys.readouterr().out


def test_vision_plan_skips_isolated_and_unscreened_partials(tmp_path):
    _partial_pdf(tmp_path, "F0PARTOK01")
    _partial_pdf(tmp_path, "F0PARTUNK1", screen_result="")
    stats, coords = recheck.plan_vision_handoff(tmp_path / "archive")
    assert [c["file_id"] for c in coords] == ["F0PARTOK01"]
    assert stats["by_code"].get("screen_unknown") == 1
