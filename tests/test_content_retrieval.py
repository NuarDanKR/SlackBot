"""B-112: content-only questions, original evidence, bounded section context."""
from types import SimpleNamespace

import pytest

from tybot import attachment_lane_eval as lane_eval
from tybot import content_retrieval, evidence_lanes, search_index


def _doc(*lines):
    return SimpleNamespace(raw_lines=[SimpleNamespace(text=text) for text in lines])


def test_table_header_inherits_its_section_but_not_the_previous_sibling():
    doc = _doc(
        "# 보고",
        "## 건축본부 2026년 진행 현장",
        "| 현장 | 추정 손익 |",
        "|---|---|",
        "| 합성A | 123 |",
        "## 토목본부 2025년 진행 현장",
        "| 현장 | 추정 손익 |",
        "|---|---|",
        "| 합성B | 456 |",
    )
    scores = [score for _line, score in content_retrieval.scored_lines(doc, "건축본부 2026년 손익")]
    assert scores[2] > scores[6]
    # Context is a retrieval hint, not a reason to enumerate all numeric rows.
    assert scores[4] == scores[8] == 0


@pytest.mark.parametrize(
    ("question", "label"),
    [
        ("가상현장 못 받은 돈 알려줘", "미수금"),
        ("가상현장 받지 못한 대금", "미수금"),
        ("새로 개설되는 현장을 알려줘", "착공예정"),
        ("추정 이익이 큰 현장", "손익"),
    ],
)
def test_source_vocabulary_expands_search_without_rewriting_the_question(question, label):
    expanded = content_retrieval.expand_query(question, question=question)
    assert expanded.startswith(question)
    assert expanded.endswith(label)
    assert content_retrieval.expand_query(expanded, question=question) == expanded


def test_ordinary_money_or_person_words_do_not_expand_to_financial_claims():
    assert content_retrieval.expand_query("받은 사람과 돈") == "받은 사람과 돈"


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
@pytest.mark.parametrize("index", ["", "chat_only"])
def test_no_filename_question_finds_the_correct_late_table(tmp_path, monkeypatch, config, index):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    suite = lane_eval.load_cases()
    body = []
    # Plenty of matching-but-wrong sections before the requested section. A
    # first-24-lines workaround cannot answer this content-only question.
    for n in range(60):
        body += [
            f"## 토목본부 {2020 + n}년 현황",
            "| 현장 | 2026년 손익 |",
            "|---|---|",
            f"| 이전{n} | 9 |",
        ]
    body += [
        "## 건축본부 2026년 진행 현장",
        "단위: 억원, VAT 제외",
        "| 현장 | 추정 손익 |",
        "|---|---|",
        "| 합성북쪽 | 321 |",
        "| 합성남쪽 | 123 |",
        "| 합계 | 444 |",
    ]
    case = {
        "id": "content-only-late-table",
        "question": "건축본부 2026년 추정 손익을 정렬해 표로 정리해",
        "terms": ["건축본부", "2026년", "손익"],
        "chat": {"count": 30, "template": "건축본부 2026년 손익은 파일 참고 {i}"},
        "attachments": [{"file_id": "F0CONTENT01", "name": "무제자료.pdf", "body": body}],
    }
    store, ctx = lane_eval.build_archive(tmp_path, suite, case)
    engine, capture = lane_eval._engine(store, config)
    with lane_eval._simulated_index(store, ctx, index):
        answer = engine.answer(case["question"], ctx, terms=case["terms"])
    sent = "\n".join(lane_eval._evidence_lines(capture))
    for gold in ("합성북쪽 | 321", "합성남쪽 | 123", "VAT 제외"):
        assert gold in sent
    assert "| 합계 | 444 |" in sent
    assert answer.evidence_refs
    assert all(ref.document_path for ref in answer.evidence_refs)

    def without_context(doc, query, tokens=None):
        tokens = search_index.tokens_of(query) if tokens is None else tokens
        for line in doc.raw_lines:
            yield line, search_index.score_line(tokens, query, "", line.text)

    monkeypatch.setattr(content_retrieval, "scored_lines", without_context)
    baseline, old_capture = lane_eval._engine(store, config)
    with lane_eval._simulated_index(store, ctx, index):
        baseline.answer(case["question"], ctx, terms=case["terms"])
    old_sent = "\n".join(lane_eval._evidence_lines(old_capture))
    assert "합성북쪽 | 321" not in old_sent


def test_sort_requests_open_the_whole_table():
    assert evidence_lanes.plan_for("추정 손익으로 정렬해").whole


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_recalled_money_context_reaches_receivables_without_a_filename(tmp_path, monkeypatch, config):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    suite = lane_eval.load_cases()
    case = {
        "id": "content-recalled-receivables",
        "chat": {"count": 0},
        "attachments": [{
            "file_id": "F0CONTENT02",
            "name": "첨부자료02.pdf",
            "body": [
                "## 정산 내역",
                "| 거래처 | 미수금 |",
                "|---|---|",
                "| 가상협력사 | 765원 |",
            ],
        }],
    }
    store, ctx = lane_eval.build_archive(tmp_path, suite, case)
    engine, capture = lane_eval._engine(store, config)
    # Even if the planner dropped the remembered wording, the original user
    # question must still supply the retrieval-only source vocabulary.
    answer = engine.answer("못 받은 돈을 알려줘", ctx, terms=["대금"])
    sent = "\n".join(lane_eval._evidence_lines(capture))
    assert "| 거래처 | 미수금 |" in sent
    assert "가상협력사 | 765원" in sent
    assert answer.evidence_refs
