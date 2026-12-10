"""AGENTS.md ↔ CLAUDE.md 계약 동기화 (P0-3, 2026-12-10).

Codex 등 CLAUDE.md 를 읽지 않는 도구는 AGENTS.md 만 본다. 두 문서가 갈리면 느슨한 쪽이
실제 규칙이 된다 — 한쪽에서 폐기한 계약(사람 요약 승인·Hermes 요약 경유)이 다른 쪽에 남아
있으면, 그 문서를 읽은 에이전트가 폐기된 길을 다시 만든다.

- 핵심 계약 낱말이 **두 문서에 다** 있어야 한다
- AGENTS.md 에 폐기된 옛 계약 문구가 남아 있으면 안 된다
- Hermes 요약 런타임 폐지(B-106 P0-1)가 AGENTS.md 에 적혀 있고, 어느 문서도 Hermes 요약을
  필수로 적지 않는다
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
CLAUDE = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")

#: (뜻, 두 문서에 다 있어야 하는 낱말)
SHARED_CONTRACT = [
    ("새 봇은 공유 런타임 profile 로만", "WorkspaceBot"),
    ("선언형 profile 모듈", "tybot.bot_profile"),
    ("독립 런타임 허용 목록 계약 시험", "test_shared_runtime_contract.py"),
    ("독립 실행 봇 금지", "independent"),
    ("사람 요약 승인 폐지", "사람 승인 없음"),
    ("digest 는 derived 저장소에만", "derived"),
    ("원문 좌표 상속", "EvidenceRef"),
    ("현재 권한으로 다시 연다", "현재 권한"),
    ("원문 → 일일 → 주간까지만", "세대 상한 2"),
    ("봇 출력 재수집 금지", "재수집 금지"),
    ("원문 우선", "원문 우선"),
    ("원문 수정·삭제 시 stale", "stale"),
    ("설계 문서", "shared-runtime-auto-digest.md"),
]


@pytest.mark.parametrize(("meaning", "word"), SHARED_CONTRACT)
def test_both_documents_carry_the_core_contract(meaning, word):
    missing = [
        name for name, text in (("AGENTS.md", AGENTS), ("CLAUDE.md", CLAUDE)) if word not in text
    ]
    assert not missing, f"{meaning}({word!r}) 가 {missing} 에 없다"


def test_the_digest_generation_chain_stops_at_weekly_in_agents():
    assert re.search(r"원문\s*→\s*일일\s*→\s*주간", AGENTS)
    assert re.search(r"원문\s*→\s*일일\s*→\s*주간", CLAUDE)


#: AGENTS.md 에 남아 있으면 안 되는 폐기된 계약.
RETIRED_CONTRACTS = [
    ("사람 승인을 digest 의 전제로 두는 옛 계약(2026-09-17)", r"사람 승인이 전제|승인 전제"),
    ("검증된 것만 다음 단계로(사람 승인 흐름)", r"검증된 것만 다음 단계로"),
    ("승인된 요약만 근거", r"승인된 요약(?:만|을)"),
    ("요약 재귀 전면 금지(옛 원칙 1 제목)", r"요약 재귀 금지"),
    ("요약 검토 DM·검토자", r"요약 검토자|검토 DM"),
    ("Hermes 가 요약을 맡는다", r"요약[^\n]{0,30}Hermes[^\n]{0,15}(?:필수|맡는다|거친다|경유)"),
    ("Hermes 가 필수 앱", r"Hermes[^\n]{0,15}필수 앱(?!이 아니)"),
]


@pytest.mark.parametrize(("meaning", "pattern"), RETIRED_CONTRACTS)
def test_agents_md_has_no_retired_contract(meaning, pattern):
    found = re.findall(pattern, AGENTS)
    assert not found, f"AGENTS.md 에 폐기된 계약이 남았다 — {meaning}: {found}"


def test_agents_md_records_the_hermes_summary_retirement():
    assert "Hermes 요약 런타임 폐지" in AGENTS
    assert "summary_engine=internal" in AGENTS
    assert "--migrate-internal" in AGENTS
    for unit in ("hermes-rpc@", "hermes-rpc-shared", "hermes-archive-pull"):
        assert unit in AGENTS, unit


def test_neither_document_requires_hermes_for_summaries():
    pattern = re.compile(r"요약[^\n]{0,30}Hermes[^\n]{0,15}(?:필수|거친다|경유)")
    for name, text in (("AGENTS.md", AGENTS), ("CLAUDE.md", CLAUDE)):
        assert not pattern.search(text), f"{name} 이 Hermes 요약을 필수로 적는다"


def test_both_documents_use_the_same_source_format():
    """출처 형식이 갈리면 두 도구가 다른 출처를 붙인다(원칙 2)."""
    for text in (AGENTS, CLAUDE):
        assert "[조직명]업무명" in text
    assert "출처: #채널" not in AGENTS
