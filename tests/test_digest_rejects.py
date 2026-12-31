"""자동 digest 대량 거절 회귀(2026-12-23, B-107 운영 결함).

12-22·23 새벽 nightly 에서 만들 날 26 중 만듦 3 — 거절이 `digest_shape`·
`digest_number_not_in_source`·`week_digest_*` 였다. 원인은 세 가지였다.

1. 숫자 대조가 **글자 그대로** 비교 — 원문 줄 머리 `2026-12-22 10:00` 의 날짜를 `12월 22일` 로
   쓰거나, `1,200 억원` 을 `1,200억원` 으로 쓰면 원문에 있는 값도 떨어졌다
2. 색인(body)·terms 의 숫자 하나가 그날 digest **전체**를 버렸다
3. 출력 상한 2,000 토큰 — 첨부 본문이 들어간 날은 JSON 이 끝나기 전에 잘렸다

지키는 선은 그대로다: 원문에 없는 숫자는 여전히 걸린다(원칙 1 digest 조건 2).
"""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

from tybot import channel_digest as cd
from tybot import channel_digest_batch as batch
from tybot import channel_digest_build as build
from tybot import channel_week_digest as week
from tybot import digest_health
from tybot.archive import writer
from tybot.evidence_refs import ARCHIVE_LINE, AttachmentRef, EvidenceRef

ROOT = Path(__file__).resolve().parents[1]
WS, CH, CHANNEL = "mgmt", "C0PLAN0001", "#팀-기획_abb110-경영계획수립"


def _ref(day: date, n: int) -> EvidenceRef:
    return EvidenceRef(
        kind=ARCHIVE_LINE,
        workspace=WS,
        channel_id=CH,
        document_path=f"workspaces/{WS}/channels/{CH}__x/raw/{day.isoformat()}.md",
        line_no=n,
        source_ts=f"10:0{n}",
        content_hash=f"{n}" * 64,
    )


TABLE = (
    "2027년 사업계획(안)\n"
    "(단위: 억원)\n"
    "| 구분 | 2026 | 2027 |\n"
    "| 매출 | 9,870 | 10,450 |\n"
    "| 영업이익 | 325 | 410 |\n"
    "부채비율 목표 185.0 % 이하, 시행일 2027.01.01.\n"
    "합계 1,500."
)

DAY = cd.DayInput(
    workspace=WS,
    channel_id=CH,
    channel=CHANNEL,
    day=date(2026, 12, 22),
    lines=(
        "2026-12-22 10:00 담당자: [첨부:변환앱위임] 사업계획.pdf → 본문 [A1]",
        "2026-12-22 10:05 담당자: 이사회 보고는 12/29(화) 예정, 기성 1,200 억원 청구",
    ),
    attachments=(("사업계획.pdf", TABLE),),
    line_refs=(_ref(date(2026, 12, 22), 1), _ref(date(2026, 12, 22), 2)),
    attachment_refs=(AttachmentRef(workspace=WS, channel_id=CH, file_id="F0PLAN0001"),),
)


def _check(body="사업계획 공유", terms=("사업계획",), sections=None):
    raw = json.dumps(
        {"body": body, "terms": list(terms), "sections": sections or {}}, ensure_ascii=False
    )
    return build.check_output(raw, cd.render_input(DAY).text, DAY)


# --- 숫자: 원문에 있는 값은 통과 ------------------------------------------------------


def test_numbers_from_the_attachment_body_pass_in_any_spacing_or_unit_form():
    draft, code = _check(
        sections={
            "figures": [
                {"text": "2027년 매출 10,450억원·영업이익 410억원 목표(문서)", "lines": ["A1"]},
                {"text": "부채비율 185% 이하, 합계 1,500", "lines": ["A1"]},
                {"text": "기성 1,200억원 청구 언급", "lines": ["L2"]},
            ]
        }
    )
    assert code == ""
    assert len(draft.sections["figures"]) == 3, draft.dropped_items


def test_dates_written_in_korean_match_the_source_date_forms():
    draft, code = _check(
        body="2026년 12월 22일 사업계획(안) 공유. 이사회 보고는 12월 29일 예정이다.",
        sections={
            "schedule": [
                {"text": "12월 29일 이사회 보고 예정", "lines": ["L2"]},
                {"text": "2027년 1월 1일 시행", "lines": ["A1"]},
            ]
        },
    )
    assert code == ""
    assert "12월 29일" in draft.body
    assert len(draft.sections["schedule"]) == 2, draft.dropped_items


# --- 숫자: 지어낸 값은 버린다 ---------------------------------------------------------


def test_an_invented_number_item_is_dropped():
    draft, code = _check(
        sections={
            "figures": [
                {"text": "매출 10,450억원 목표", "lines": ["A1"]},
                {"text": "매출 11,000억원 목표", "lines": ["A1"]},  # 원문에 없다
                {"text": "영업이익 410조원", "lines": ["A1"]},  # 단위가 다르다
                {"text": "매출 9,870억원", "lines": ["L2"]},  # 다른 줄의 숫자
            ]
        }
    )
    assert code == ""
    assert [i.text for i in draft.sections["figures"]] == ["매출 10,450억원 목표"]
    assert draft.dropped_items.count(build.DROP_NUMBER) == 3


def test_a_bare_number_does_not_borrow_a_unit_without_a_declaration():
    plain = cd.DayInput(
        workspace=WS,
        channel_id=CH,
        channel=CHANNEL,
        day=date(2026, 12, 22),
        lines=("2026-12-22 10:00 담당자: 매출 1,200 확정",),
        line_refs=(_ref(date(2026, 12, 22), 1),),
    )
    raw = json.dumps(
        {
            "body": "매출 확정",
            "terms": [],
            "sections": {
                "figures": [
                    {"text": "매출 1,200억원 확정", "lines": ["L1"]},
                    {"text": "매출 1,200 확정", "lines": ["L1"]},
                ]
            },
        },
        ensure_ascii=False,
    )
    draft, code = build.check_output(raw, cd.render_input(plain).text, plain)
    assert code == ""
    assert [i.text for i in draft.sections["figures"]] == ["매출 1,200 확정"]


def test_one_bad_sentence_never_sinks_the_whole_day():
    draft, code = _check(
        body="사업계획(안) 공유. 매출 99,999억원 달성 보고. 이사회는 12월 29일 예정.",
        terms=("사업계획", "2030년 비전", "KPI"),
        sections={"important": [{"text": "사업계획(안) 공유", "lines": ["L1", "A1"]}]},
    )
    assert code == ""
    assert "99,999" not in draft.body and "12월 29일" in draft.body
    assert draft.terms == ("사업계획", "KPI")
    assert build.DROP_BODY_NUMBER in draft.dropped_items
    assert build.DROP_TERM_NUMBER in draft.dropped_items
    assert draft.sections["important"]


def test_a_body_made_only_of_invented_numbers_is_still_rejected():
    draft, code = _check(body="매출 99,999억원 달성.")
    assert draft is None and code == build.REJECT_NUMBER


def test_the_reject_detail_carries_shapes_never_values():
    outcome = build.generate(
        DAY, _Router(json.dumps({"body": "매출 12,345억원 달성.", "terms": []})), model="m"
    )
    assert outcome.code == build.REJECT_NUMBER
    assert outcome.detail["where"] == "body" and outcome.detail["numbers"] == ["99999억"]
    dumped = json.dumps(outcome.detail, ensure_ascii=False)
    assert "12345" not in dumped and "12,345" not in dumped and "매출" not in dumped


# --- 형식: 긴 첨부 날 ----------------------------------------------------------------


class _Router:
    def __init__(self, text, stop_reason="end_turn"):
        self.text, self.stop_reason, self.calls = text, stop_reason, []

    def complete(self, messages, **kw):
        self.calls.append(kw)
        return SimpleNamespace(
            text=self.text,
            model="m",
            provider="p",
            cost_usd=0.01,
            input_tokens=1000,
            output_tokens=kw.get("max_tokens", 0),
            stop_reason=self.stop_reason,
        )


def test_a_long_attachment_day_gets_room_to_finish_its_json():
    router = _Router(json.dumps({"body": "사업계획 공유", "terms": []}, ensure_ascii=False))
    build.generate(DAY, router, model="m")
    assert router.calls[0]["max_tokens"] >= 6_000


def test_a_cut_off_output_is_named_as_truncated_not_shape():
    cut = '{"body": "사업계획 공유", "terms": ["사업"], "sections": {"important": [{"text": "사'
    outcome = build.generate(DAY, _Router(cut, stop_reason="max_tokens"), model="m")
    assert outcome.draft is None and outcome.code == build.REJECT_TRUNCATED
    assert outcome.detail["stop_reason"] == "max_tokens"


# --- 주간 ----------------------------------------------------------------------------


def test_a_week_merge_passes_dates_across_days_and_the_week_span():
    mon, wed = date(2026, 12, 14), date(2026, 12, 16)
    days = [
        cd.DayInput(
            workspace=WS,
            channel_id=CH,
            channel=CHANNEL,
            day=mon,
            lines=("2026-12-14 09:00 담당: 주간 회의 자료 공유",),
            line_refs=(_ref(mon, 1),),
        ),
        DAY.__class__(
            **{
                **DAY.__dict__,
                "day": wed,
                "lines": ("2026-12-16 10:00 담당: [첨부:변환앱위임] 사업계획.pdf → 본문 [A1]",),
                "line_refs": (_ref(wed, 1),),
            }
        ),
    ]
    merged = week.merge_week(days, mon)
    raw = json.dumps(
        {
            "body": "12월 14일~20일 주간 회의와 2027년 사업계획(안) 공유.",
            "terms": ["주간회의"],
            "sections": {
                "schedule": [
                    {"text": "12월 14일 주간 회의, 12월 16일 사업계획 공유", "lines": ["L1", "L2"]},
                ],
                "figures": [{"text": "2027년 매출 10,450억원 목표", "lines": ["L2", "A1"]}],
            },
        },
        ensure_ascii=False,
    )
    outcome = week.generate(merged, _Router(raw), model="m")
    assert outcome.code == "", outcome.detail
    assert outcome.draft.sections["schedule"] and outcome.draft.sections["figures"]
    assert "20일" in outcome.draft.body


# --- 거절된 날은 다음 회차에 다시 ---------------------------------------------------


def _archive(root: Path) -> None:
    for day in (9, 10, 11):
        writer.ingest(
            root,
            workspace=WS,
            channel="#팀-기획_abb110-사업계획",
            channel_id=CH,
            acl=["#x"],
            messages=[
                writer.IncomingMessage(
                    datetime(2026, 11, day, 1, tzinfo=UTC), "담당", f"부채비율 {day}"
                )
            ],
        )


class _Conn:
    def __init__(self, current=None):
        self.current = current or {}
        self.commits = 0

    def cursor(self):
        conn = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=()):
                pass

            def fetchall(self):
                return [{"day": d, "revision": r} for d, r in conn.current.items()]

        return C()

    def commit(self):
        self.commits += 1


def test_a_rejected_day_is_planned_again_next_run(tmp_path):
    _archive(tmp_path)
    window = {"since": date(2026, 11, 11), "until": date(2026, 11, 11)}
    first = batch.plan(_Conn(), tmp_path, [(WS, CH)], **window)
    stats = batch.run(_Conn(), first, _Router("엉터리"), max_calls=10)
    assert stats.rejected == {"digest_shape": 1} and stats.made == 0
    again = batch.plan(_Conn(), tmp_path, [(WS, CH)], **window)
    assert [d.day for d in again.todo] == [date(2026, 11, 11)]


def test_nightly_retries_recent_days_that_still_have_no_digest(tmp_path):
    _archive(tmp_path)
    days = cd.collect_channel_days(tmp_path, WS, CH)
    made = {days[1].day: "older-revision"}  # 11-10 은 (옛 판이라도) 현재 digest 가 있다
    p = batch.plan(
        _Conn(made),
        tmp_path,
        [(WS, CH)],
        since=date(2026, 11, 11),
        until=date(2026, 11, 11),
        retry_since=date(2026, 11, 9),
    )
    assert [d.day for d in p.todo] == [date(2026, 11, 11), date(2026, 11, 9)]
    assert p.retry_days == 1


# --- 종료 코드·보이는 거절률 ---------------------------------------------------------


def _script():
    spec = importlib.util.spec_from_file_location(
        "build_channel_digests", ROOT / "scripts/build_channel_digests.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_some_rejections_are_a_normal_run_but_all_rejected_is_a_failure():
    script = _script()
    some = batch.RunStats(made=5)
    some.rejected["digest_number_not_in_source"] = 2
    assert script.exit_code(some) == script.EXIT_OK
    none_made = batch.RunStats()
    none_made.rejected["digest_shape"] = 4
    assert script.exit_code(none_made) == script.EXIT_REJECTED
    assert script.exit_code(batch.RunStats()) == script.EXIT_OK
    assert script.exit_code(None) == script.EXIT_OK


def test_health_shows_the_reject_rate_and_codes():
    rows = [
        {
            "kind": "nightly",
            "state": "done",
            "made": 3,
            "unchanged": 7,
            "rejected": {"digest_shape": 12, "week_digest_shape": 4},
            "deferred_budget": 0,
            "skipped_over_cap": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 1.0,
        },
    ]
    totals = digest_health.run_totals(rows)
    assert totals["rejectedByCode"] == {"digest_shape": 12, "week_digest_shape": 4}
    assert totals["rejectRate"] == round(16 / 19, 4)


def test_a_unit_declaration_only_covers_its_own_attachment_block():
    """`(단위: 억원)` 은 그 첨부 표 안의 수에만 붙는다 — 대화 줄 「3번 안건」·날짜가 억원이 되지 않는다."""
    from tybot import digest_numbers

    src = cd.render_input(DAY).text
    allowed = digest_numbers.source_keys(src)
    assert not digest_numbers.unsupported("매출 9,870억원", allowed)
    assert digest_numbers.unsupported("22억원 청구", allowed) == {("22", "억")}
    assert digest_numbers.unsupported("410조원", allowed) == {("410", "조")}


def test_unit_declaration_scan_stays_linear_on_long_whitespace():
    """`단위` 뒤 긴 공백이 정규식 되돌아가기로 배치를 멈추지 않는다."""
    import time

    from tybot import digest_numbers as dn

    text = "단위" + " " * 6000 + "x"
    start = time.monotonic()
    assert list(dn._DECLARED.finditer(text)) == []
    assert time.monotonic() - start < 0.5
    for ok in ("(단위: 억원)", "단위:백만원", "[단위 : 원]", "단위：천원"):
        assert dn._DECLARED.search(ok), ok


def test_an_unnamed_counter_unit_does_not_borrow_a_money_value():
    """원문 `410억` 이 digest 의 `410세대`·`410달러` 를 받쳐 주지 않는다."""
    from tybot import digest_numbers as dn

    allowed = dn.source_keys("[A1] [첨부: 보고]\n공사비 410억 집행", attachment=None)
    assert dn.unsupported("입주 410세대", allowed)
    assert dn.unsupported("수출 410달러", allowed)
    assert not dn.unsupported("공사비 410억", allowed)
    assert not dn.unsupported("410억 중 일부", allowed)


def test_a_unit_declaration_reaches_only_later_attachment_numbers():
    """선언은 첨부 안, 선언 뒤의 단위 없는 수에만 — 대화 줄·날짜·시각·선언 앞 수는 아니다."""
    from tybot import digest_numbers as dn

    chat = "2026-12-22 10:00 3번 안건 (단위: 억원) 논의"
    assert dn.unsupported("3억원", dn.source_keys(chat))
    assert dn.unsupported("10억원", dn.source_keys(chat))

    att = "[A1] [첨부: 표]\n작성 12.22(화) 7번 표\n(단위: 억원)\n토공 1,200\n09:30 확인"
    allowed = dn.source_keys(att)
    assert not dn.unsupported("토공 1,200억원", allowed)
    assert dn.unsupported("7억원", allowed)
    assert dn.unsupported("22억원", allowed)
    assert dn.unsupported("30억원", allowed)

    assert dn.unsupported("3억원", dn.source_keys("3번 (단위: 억원)", attachment=False))
    assert not dn.unsupported(
        "1,200억원", dn.source_keys("(단위: 억원)\n토공 1,200", attachment=True)
    )


# --- 확인필요(check) 섹션 (2026-12-24 오너 결정) ---------------------------------------


def test_the_check_section_is_kept_with_the_same_number_and_coordinate_rules():
    """검토·대조 지적은 현안이 아니라 확인필요 — 숫자·좌표 검사는 다른 섹션과 같다."""
    draft, code = _check(
        sections={
            "issues": [{"text": "이사회 보고 12/29(화) 예정", "lines": ["L2"]}],
            "check": [
                {"text": "사업계획 문서 부채비율 185% 와 본문 수치 대조 필요", "lines": ["A1"]},
                {"text": "부채비율 210% 로 별첨과 불일치", "lines": ["A1"]},  # 원문에 없는 숫자
                {"text": "좌표 없는 지적", "lines": []},
            ],
        }
    )
    assert code == ""
    assert [i.text for i in draft.sections["check"]] == [
        "사업계획 문서 부채비율 185% 와 본문 수치 대조 필요"
    ]
    assert build.DROP_NUMBER in draft.dropped_items and build.DROP_NO_REF in draft.dropped_items
    assert [i.text for i in draft.sections["issues"]] == ["이사회 보고 12/29(화) 예정"]
    saved = build.sections_json(DAY, draft)
    assert list(saved) == ["issues", "check"] and saved["check"][0]["refs"][0]["kind"] == "attachment"


def test_the_prompt_separates_review_findings_from_issues_and_forbids_invented_ones():
    from tybot import channel_week_digest as week

    assert build.SECTIONS["check"] == "확인필요"
    assert list(build.SECTIONS).index("check") == list(build.SECTIONS).index("issues") + 1
    for prompt in (build.SYSTEM_PROMPT, week.WEEK_PROMPT):
        assert '"check": []' in prompt and "확인필요(check)" in prompt
        assert "현안(issues)은 진행 중인 업무와 결정을 기다리는 사항만" in prompt
        assert "새로 찾아내 쓰지 않는다" in prompt
    # 프롬프트가 바뀌었으니 판이 올라간다(최근 범위만 다시 만든다)
    assert cd.PROMPT_REVISION == "2026-12-31.1"
    for prompt in (build.SYSTEM_PROMPT, week.WEEK_PROMPT):
        assert "그 문장만 따로 읽어도" in prompt and "문서 이름으로 시작한다" in prompt
