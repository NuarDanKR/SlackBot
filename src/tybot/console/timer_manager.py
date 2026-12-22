"""관리 콘솔의 TYBot systemd 타이머 조회·제어."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

from . import reader

KST = timezone(timedelta(hours=9))
HELPER_DEFAULT = "/usr/local/libexec/tybot-console-timers"
ALLOWED_ACTIONS = frozenset({"enable", "disable", "run", "schedule"})

# `tybot-bot-executor.timer` 는 B-105 에서 퇴역했다(독립 런타임 종료). 콘솔에서 켤 수 없다.
TIMERS = {
    "tybot-account-sync.timer": {
        "label": "콘솔 계정 동기화",
        "description": "Slack 을 쓰는 재직자에게 게스트 계정을 주고, 퇴직·Slack 삭제 시 멈춥니다.",
        "default": "fixed-twice-daily",
        "presets": {},
    },
    "tybot-business-executor.timer": {
        "label": "업무 코드 빌드·배포(B-114)",
        "description": "제출된 업무 코드 판을 네트워크 없는 컨테이너에서 빌드·가짜 사례 시험하고, "
        "관리자가 승인한 판만 격리 컨테이너로 띄워 health 를 봅니다. 끄면 새 빌드·배포·health "
        "확인이 멈춥니다(TYBot 은 업무 코드 없이 답합니다). 업무 코드 봇이 없으면 할 일이 없습니다.",
        "default": "fixed-1m",
        "presets": {},
    },
    "tybot-channel-digest.timer": {
        "label": "자동 요약(일일·주간·소급)",
        "description": "매일 밤 수집 중 전 채널의 최근 3일·끝난 주를 요약하고 소급 큐를 처리합니다. "
        "**기본으로 켜져 있습니다**(배포가 처음 한 번 켬, 끄면 배포가 다시 켜지 않음). 원문 지문이 "
        "같은 날은 모델을 부르지 않고, batch 예산 풀 상한에 닿으면 남은 것은 다음 밤으로 넘깁니다. "
        "꺼 두면 요약·조직장 보고의 재료가 멈춥니다(원문 검색은 그대로).",
        "default": "fixed-daily-0410",
        "presets": {},
    },
    "tybot-collect.timer": {
        "label": "정기 백필",
        "description": "실시간 수집에서 빠진 업무시간 대화를 보충합니다.",
        "default": "business-hourly",
        "presets": {
            "business-hourly": "업무시간 매시",
            "business-30m": "업무시간 30분마다",
            "all-hours-hourly": "하루 종일 매시",
        },
    },
    "tybot-embedding-index.timer": {
        "label": "임베딩 색인",
        "description": "켜진 워크스페이스의 원문을 30분마다 한 회차씩 벡터 색인에 넣습니다. "
        "켜진 워크스페이스가 없으면 모델을 부르지 않습니다.",
        "default": "fixed-30m",
        "presets": {},
    },
    "tybot-org-report.timer": {
        "label": "조직장 자동 보고",
        "description": "5분마다 보고 정책(콘솔 「자동 요약」)을 보고, 켜진 보고를 조직장에게 DM 으로 "
        "보냅니다(기본: 월 07:30 주간 · 화~금 07:30 전날 일간, VIPBot 권한 조직장은 VIPBot 조직별 "
        "요약도). 정책이 꺼져 있으면 아무것도 보내지 않습니다.",
        "default": "fixed-5m",
        "presets": {},
    },
    "tybot-org-sync.timer": {
        "label": "조직·인사 동기화",
        "description": "내부망이 올린 조직·인사 스냅샷을 매시 확인해 반영합니다. 새 스냅샷이 "
        "없으면 아무것도 하지 않습니다. 행 수 급감·순환·PII 가 보이면 반영하지 않고 직전 조직을 "
        "유지합니다(실패로 표시). 조직장이 바뀌면 다음 보고 회차부터 새 조직장에게 갑니다.",
        "default": "fixed-hourly",
        "presets": {},
    },
    "tybot-required-apps.timer": {
        "label": "필수 앱 강제 초대",
        "description": "TYBot 이 있는 채널마다 빠진 필수 앱(Archiver·rhwp)을 TYBot 권한으로 "
        "다시 초대합니다. 사람이 내보낸 앱도 넣습니다(2026-12-09 오너 결정). TYBot 이 없는 "
        "채널은 넣지 못하고 실행 로그에 목록으로 남깁니다. Hermes 는 요약을 TYBot 이 직접 하게 "
        "되어 넣지 않습니다(B-106).",
        "default": "fixed-hourly",
        "presets": {},
    },
    "tybot-schedule-dm.timer": {
        "label": "일정 DM 알림",
        "description": "예정된 일정을 10분·30분 전에 개인 DM으로 알립니다.",
        "default": "fixed-1m",
        "presets": {},
    },
    "tybot-schedule-sync.timer": {
        "label": "일정 동기화",
        "description": "Oracle에서 만든 일정 스냅샷을 PostgreSQL에 반영합니다.",
        "default": "fixed-1m",
        "presets": {},
    },
    "tybot-tidy.timer": {
        "label": "아카이브 점검",
        "description": "수집 중단·문서 형식·PII 상태를 주기적으로 점검합니다.",
        "default": "15m",
        "presets": {"5m": "5분마다", "15m": "15분마다", "30m": "30분마다", "60m": "매시간"},
    },
    "tybot-update.timer": {
        "label": "자동 업데이트",
        "description": "업무시간에 새 커밋을 확인하고 테스트를 통과한 버전을 배포합니다.",
        "default": "business-10m",
        "presets": {
            "business-10m": "평일 업무시간 10분마다",
            "business-30m": "평일 업무시간 30분마다",
            "business-hourly": "평일 업무시간 매시",
        },
    },
}


#: 바꿀 수 없는 주기의 표시 이름
FIXED_LABELS = {
    "fixed-1m": "매분(고정)",
    "fixed-5m": "5분마다(고정)",
    "fixed-30m": "30분마다(고정)",
    "fixed-hourly": "매시(고정)",
    "fixed-twice-daily": "매일 07:10·12:40(고정)",
    "fixed-daily-0410": "매일 04:10(고정)",
}


class TimerManagerError(RuntimeError):
    """허용되지 않았거나 systemd에서 처리하지 못한 타이머 작업."""


def _run(args: list[str]) -> str:
    helper = os.getenv("CONSOLE_TIMER_HELPER", HELPER_DEFAULT)
    try:
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", helper, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise TimerManagerError(f"배치 관리 헬퍼 실행 실패: {e}") from e
    if result.returncode != 0:
        detail = (result.stderr or "systemd 권한과 타이머 설치 상태를 확인하세요.").strip()
        raise TimerManagerError(f"배치 작업 실패: {detail}")
    return result.stdout


def snapshot() -> list[dict]:
    rows: dict[str, list[str]] = {}
    for line in _run(["list"]).splitlines():
        parts = line.split("\t")
        if len(parts) == 8 and parts[0] in TIMERS:
            rows[parts[0]] = parts
    if len(rows) != len(TIMERS):
        missing = sorted(set(TIMERS) - set(rows))
        raise TimerManagerError(f"배치 상태 응답이 불완전합니다: {', '.join(missing)}")

    result = []
    for unit, meta in TIMERS.items():
        parts = rows[unit]
        preset = parts[7] if parts[7] != "default" else str(meta["default"])
        presets = meta["presets"]
        schedule_label = FIXED_LABELS.get(preset) or presets.get(preset, preset)
        result.append(
            {
                "unit": unit,
                "label": meta["label"],
                "description": meta["description"],
                "enabled": parts[1] == "enabled",
                "active": parts[2] == "active",
                "state": parts[3],
                "nextRun": None if parts[4] in {"", "-", "n/a"} else parts[4],
                "lastRun": None if parts[5] in {"", "-", "n/a"} else parts[5],
                "lastResult": parts[6] or "unknown",
                "preset": preset,
                "scheduleLabel": schedule_label,
                "scheduleEditable": bool(presets),
                "presets": [{"value": key, "label": label} for key, label in presets.items()],
            }
        )
    return result


def apply(unit: str, action: str, preset: str | None = None) -> list[dict]:
    if unit not in TIMERS:
        raise TimerManagerError("관리할 수 없는 타이머입니다.")
    if action not in ALLOWED_ACTIONS:
        raise TimerManagerError("허용되지 않은 배치 작업입니다.")
    args = [action, unit]
    if action == "schedule":
        presets = TIMERS[unit]["presets"]
        if not preset or preset not in presets:
            raise TimerManagerError("이 타이머에 허용되지 않은 실행 주기입니다.")
        args.append(preset)
    _run(args)
    return snapshot()


def audit(actor: str, email: str, unit: str, action: str, preset: str | None, result: str) -> None:
    path = reader.qa_log_dir() / "timer-actions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "at": datetime.now(KST).isoformat(timespec="seconds"),
        "actor": actor,
        "email": email,
        "unit": unit,
        "action": action,
        "preset": preset,
        "result": result,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
