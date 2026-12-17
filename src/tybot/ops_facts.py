"""운영 사실 질의 — 「VIPBot 과 DM 가능한 인원은 누구인가?」 를 **정본 DB** 로 답한다.

2026-12-17 운영 사례: 이 질문이 업무 질문(search)으로 분류돼 Slack 원문만 검색했고,
「명단이 없다」 고 답했다. 봇을 누가 쓸 수 있는지는 대화에 적힌 사실이 아니라 **지금의
운영 상태**다 — 원문에서 추정하면 틀리거나(옛 대화), 없다고 답한다(원문에 없으니까).

## 무엇을 읽나 (고정 질의만 — 임의 SQL·시크릿 없음)

| 의미 | 정본 | 판정 |
|---|---|---|
| 권한이 부여된 사람(`granted`) | `bot_access`(회수 안 된 줄) · `employee` | `bot_access.decide_for_emp` |
| 지금 그 워크스페이스에서 DM 을 쓸 수 있는 사람(`usable_now`) | 위 + `user_identity` + VIPBot 연결(`bot_identity.runtime_workspaces`) + 근거 채널 | `bot_access.may_use_bot` (+ `source_channels`) |
| 보고 DM 수신자로 지정된 사람(`report_recipient`) | `perspective_policy` · `perspective_recipient` · 조직장 | `perspective_report.units` (읽기 전용 재사용) + `decide_for_emp` |

판정 규칙을 여기서 다시 만들지 않는다 — 위 함수를 **호출**한다. 봇이 실제로 내릴 판정과
명단이 어긋나면 이 도구는 거짓말을 한다.

## 공개 범위 (원칙 3: 막는 쪽이 기본값)

- 이름·사번이 든 **타인 명단**은 승인된 명단 관리자에게, **DM 에서만** 보인다.
- 그 밖의 사람에게는 **본인 상태**와 **워크스페이스별 인원 수**만 준다.
- 승인된 명단 관리자의 정본은 아직 없다(`roster_admin` 참고) — 그래서 지금은 모두 본인
  상태·인원 수만 받는다. 콘솔 계정 역할(admin)과 VIPBot 사용 권한은 서로 다른 권한이며
  어느 쪽도 다른 쪽을 대신하지 않는다.

## 실패는 0 명이 아니다

DB 연결 실패·판정 실패(`check_failed`)·연결 목록 조회 실패는 **「확인하지 못함」** 으로
답한다. 그 상태로 인원을 세면 「0명」 이 되고, 사람은 그것을 사실로 읽는다.

로그·QA 에는 개수와 고정 코드만 남긴다(이름·사번·Slack ID 금지).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import bot_access, clarify

logger = logging.getLogger("tybot.ops_facts")

KST = timezone(timedelta(hours=9))

KIND = "ops_fact"

TOPIC_BOT_ACCESS = "bot_access"
TOPIC_CONNECTION = "connection"
TOPIC_UNMANAGED_BOT = "unmanaged_bot"

GRANTED = "granted"
USABLE_NOW = "usable_now"
REPORT_RECIPIENT = "report_recipient"
MEANINGS = (GRANTED, USABLE_NOW, REPORT_RECIPIENT)

MEANING_TITLES = {
    GRANTED: "권한이 부여된 사람",
    USABLE_NOW: "지금 VIPBot DM 을 쓸 수 있는 사람",
    REPORT_RECIPIENT: "VIPBot 보고 DM 수신자로 지정된 사람",
}
MEANING_RULES = {
    GRANTED: "콘솔에서 준 사용 권한 줄이 회수·만료되지 않았고 재직 중",
    USABLE_NOW: (
        "권한 유효 + 재직 + 그 워크스페이스의 Slack↔사번 매핑 + VIPBot 연결(검증·활성) "
        "+ VIP 근거 채널 등록"
    ),
    REPORT_RECIPIENT: "켜진 관점 보고(CEO·CFO·본부장·조직장)의 받는 사람 — 보내는 순간 권한을 다시 본다",
}

#: 결과 코드. 로그·QA 에 남는 값은 이것뿐이다.
RESULT_OK = "ok"
RESULT_PARTIAL = "partial"
RESULT_UNAVAILABLE = "unavailable"
RESULT_CLARIFY = "clarify"

DB_UNAVAILABLE = "db_unavailable"
QUERY_FAILED = "query_failed"
CONNECTION_UNKNOWN = "connection_unknown"
SOURCES_UNCONFIRMED = "sources_unconfirmed"

#: 판정 코드를 사람 말로. 코드는 함께 보인다 — 콘솔 「확인」 과 같은 값이라 대조할 수 있다.
CODE_LABELS = {
    bot_access.ALLOWED: "사용 가능",
    bot_access.NO_IDENTITY: "이 워크스페이스 Slack↔사번 매핑 없음(첫 DM 때 회사 메일로 연결될 수 있음)",
    bot_access.UNKNOWN_EMPLOYEE: "사번이 인사 정보에 없음",
    bot_access.INACTIVE_EMPLOYEE: "퇴직",
    bot_access.NO_GRANT: "권한 없음",
    bot_access.EXPIRED: "권한 만료",
    bot_access.CHECK_FAILED: "확인 실패",
    "no_sources": "VIP 근거 채널 미확인",
}

# --- 분류 -------------------------------------------------------------------
#
# **봇을 가리키는 말이 있어야** 운영 질의다. 「법무팀 결재 권한 누구야?」 같은 업무 질문을
# 정본 DB 로 끌어오면 아카이브 검색이 사라진다. `로봇` 은 봇이 아니다.
_VIP_RE = re.compile(r"vip\s*(?:봇|bot)|vipbot|브이아이피\s*봇", re.IGNORECASE)
_TYBOT_RE = re.compile(r"ty\s*(?:봇|bot)|티와이\s*봇", re.IGNORECASE)
_BOT_RE = re.compile(r"(?<!로)봇|(?<![a-z])bot", re.IGNORECASE)

_ACCESS_RE = re.compile(
    r"(권한|사용\s*(?:가능|할\s*수|하는|자|권)|쓸\s*수|쓰는|쓰고\s*있는|이용\s*(?:가능|할\s*수|자)|"
    r"\bdm\b|dm(?=[가-힣\s?]|$)|디엠|대화\s*(?:가능|할\s*수|하는)|접근|"
    r"수신|받는\s*사람|받을\s*사람|보고\s*(?:대상|받)|대상자)",
    re.IGNORECASE,
)
_WHO_RE = re.compile(
    r"(누구|누가|인원|명단|목록|리스트|사람|몇\s*명|대상자|나는|저는|내가|제가|나도|저도|"
    r"되나|되니|돼\?|되는지|가능한가|가능해|있나|있어\?|있는지)",
    re.IGNORECASE,
)
_CONNECTION_RE = re.compile(
    r"(연결|설치|붙어|들어가\s*있|추가)\S{0,6}\s*(?:된|돼|되어|있는)?\s*"
    r"(워크스페이스|ws|어디|어느)|(워크스페이스|어디|어느)\S{0,10}\s*(연결|설치|붙어)",
    re.IGNORECASE,
)

_REPORT_RE = re.compile(
    r"((보고|리포트|브리핑)\s*(?:dm|디엠)?\s*\S{0,6}\s*(받|수신|대상|지정)|수신자|수신\s*대상)",
    re.IGNORECASE,
)
_GRANTED_RE = re.compile(
    r"(권한\s*(?:이|을|을\s*)?\s*(?:부여|받은|있는|가진|준|등록)|부여된|부여받|허가된|"
    r"등록된\s*사람|권한자)",
)
_USABLE_RE = re.compile(
    r"((?:\bdm\b|dm(?=[가-힣\s?]|$)|디엠|대화|메시지)\s*\S{0,6}\s*(?:가능|할\s*수|쓸\s*수|보낼|되는)|"
    r"지금\s*(?:쓸|사용)|쓸\s*수\s*있|사용\s*(?:가능|할\s*수)|이용\s*(?:가능|할\s*수))",
    re.IGNORECASE,
)
_SELF_RE = re.compile(r"(나는|저는|내가|제가|나도|저도|난\s|전\s|본인)")
_DM_RE = re.compile(r"\bdm\b|dm(?=[가-힣\s?]|$)|디엠|대화", re.IGNORECASE)


@dataclass(frozen=True)
class OpsQuery:
    topic: str
    bot: str = ""
    meaning: str = ""  # 비면 모호 — 되묻는다
    self_only: bool = False


def _bot_of(text: str, current_bot: str) -> str:
    if _VIP_RE.search(text):
        return "vipbot"
    if _TYBOT_RE.search(text):
        return "tybot"
    return current_bot or ""


def parse(text: str, *, current_bot: str = "") -> OpsQuery | None:
    """운영 사실 질의면 그 모양을, 아니면 None.

    분류(`asks_ops_fact`)와 실행이 **같은 함수**를 본다 — 둘이 갈리면 운영 질의로 보내 놓고
    「무엇을 물었는지 모른다」 가 된다.
    """
    body = str(text or "").strip()
    if not body or not mentions_bot(body):
        return None
    bot = _bot_of(body, current_bot)
    if not (_ACCESS_RE.search(body) and _WHO_RE.search(body)):
        return OpsQuery(TOPIC_CONNECTION, bot=bot) if _CONNECTION_RE.search(body) else None
    if bot and bot not in bot_access.BOTS:
        return OpsQuery(TOPIC_UNMANAGED_BOT, bot=bot)
    found = []
    if _REPORT_RE.search(body):
        found.append(REPORT_RECIPIENT)
    else:
        if _GRANTED_RE.search(body):
            found.append(GRANTED)
        if _USABLE_RE.search(body):
            found.append(USABLE_NOW)
        if found == [GRANTED, USABLE_NOW] and _DM_RE.search(body):
            # 「DM 권한 있는 사람」 — 묻는 것은 지금 DM 을 쓸 수 있느냐다.
            found = [USABLE_NOW]
    meaning = found[0] if len(found) == 1 else ""
    return OpsQuery(
        TOPIC_BOT_ACCESS,
        bot=bot if bot in bot_access.BOTS else "",
        meaning=meaning,
        self_only=bool(_SELF_RE.search(body)),
    )


def asks_ops_fact(text: str) -> bool:
    return parse(text) is not None


def mentions_bot(text: str) -> bool:
    """LLM 분해기가 `ops_fact` 를 골라도 봇을 가리키는 말이 없으면 받지 않는다."""
    body = str(text or "")
    return bool(_BOT_RE.search(body) or _VIP_RE.search(body) or _TYBOT_RE.search(body))


# --- 고정 질의 ----------------------------------------------------------------

GRANTEES_SQL = """
SELECT DISTINCT a.emp_no, e.name
  FROM bot_access a
  JOIN employee e ON e.emp_no = a.emp_no
 WHERE a.bot = %(bot)s AND a.revoked_at IS NULL
 ORDER BY a.emp_no
"""

IDENTITIES_SQL = """
SELECT workspace, slack_user, emp_no
  FROM user_identity
 WHERE workspace = ANY(%(workspaces)s) AND emp_no = ANY(%(emp_nos)s)
 ORDER BY workspace, emp_no, slack_user
"""

NAMES_SQL = "SELECT emp_no, name FROM employee WHERE emp_no = ANY(%(emp_nos)s)"


def _get(row, key: str, index: int):
    return row[key] if isinstance(row, dict) else row[index]


@dataclass(frozen=True)
class Person:
    emp_no: str
    name: str
    code: str
    workspace: str = ""
    perspective: str = ""


@dataclass
class Facts:
    """한 번의 조회 결과. `failures` 가 있으면 인원 수를 사실로 말하지 않는다."""

    meaning: str
    as_of: datetime
    result: str = RESULT_OK
    people: list[Person] = field(default_factory=list)
    workspaces: list[str] | None = None
    failures: list[str] = field(default_factory=list)
    perspectives: dict[str, str] = field(default_factory=dict)  # key → 제목(켜진 것)

    def fail(self, code: str) -> None:
        if code not in self.failures:
            self.failures.append(code)


def granted(conn, *, bot: str) -> list[Person]:
    """회수 안 된 권한 줄이 있는 사람마다 `decide_for_emp` 판정. 만료·퇴직도 코드로 남긴다."""
    with conn.cursor() as cur:
        cur.execute(GRANTEES_SQL, {"bot": bot})
        rows = cur.fetchall()
    out = []
    for row in rows:
        emp_no = str(_get(row, "emp_no", 0))
        decision = bot_access.decide_for_emp(conn, bot=bot, emp_no=emp_no)
        out.append(Person(emp_no, str(_get(row, "name", 1) or ""), decision.code))
    return out


def usable_now(conn, *, bot: str, workspaces: list[str]) -> list[Person]:
    """VIPBot 이 연결된 워크스페이스마다, 권한 줄이 있는 사람의 실제 판정(`may_use_bot`).

    매핑이 없는 워크스페이스는 `no_identity` 다 — `may_use_bot` 이 그 경우 내리는 값이다.
    """
    people = granted(conn, bot=bot)
    if not people or not workspaces:
        return []
    names = {p.emp_no: p.name for p in people}
    with conn.cursor() as cur:
        cur.execute(IDENTITIES_SQL, {"workspaces": list(workspaces), "emp_nos": list(names)})
        rows = cur.fetchall()
    mapped: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        key = (str(_get(row, "workspace", 0)), str(_get(row, "emp_no", 2)))
        mapped.setdefault(key, []).append(str(_get(row, "slack_user", 1)))
    out = []
    for workspace in workspaces:
        for emp_no, name in names.items():
            users = mapped.get((workspace, emp_no), [])
            if not users:
                out.append(Person(emp_no, name, bot_access.NO_IDENTITY, workspace))
                continue
            codes = [
                bot_access.may_use_bot(conn, bot=bot, workspace=workspace, slack_user=user).code
                for user in users
            ]
            code = bot_access.ALLOWED if bot_access.ALLOWED in codes else codes[0]
            out.append(Person(emp_no, name, code, workspace))
    return out


def report_recipients(conn, *, workspaces: list[str]) -> tuple[list[Person], dict[str, str]]:
    """켜진 관점 보고의 받는 사람. 보고 계획(`perspective_report.units`)을 그대로 읽는다.

    보고 코드는 읽기만 한다 — 수신자 규칙을 여기 다시 쓰면 보고와 명단이 갈린다.
    """
    from . import perspective_report as pr

    policy = pr.load_policy(conn)
    enabled = {
        key: p
        for key, p in pr.PERSPECTIVES.items()
        if (policy.get(key) or {}).get("enabled") and (policy.get(key) or {}).get("kinds")
    }
    by_hq = {o for p in enabled.values() if p.key == "hq_head" for o in p.orgs}
    seen: dict[tuple[str, str], Person] = {}
    for key, perspective in enabled.items():
        for unit in pr.units(conn, perspective, list(workspaces)):
            if perspective.dynamic and unit.orgs and unit.orgs[0] in by_hq:
                continue  # `perspective_report.plan` 과 같다 — 그 본부는 본부장 관점이 맡는다
            for rec in unit.recipients:
                if (key, rec.emp_no) in seen:
                    continue
                code = bot_access.decide_for_emp(conn, bot=pr.BOT, emp_no=rec.emp_no).code
                seen[(key, rec.emp_no)] = Person(
                    rec.emp_no, "", code, rec.workspace, perspective=key
                )
    people = list(seen.values())
    if people:
        with conn.cursor() as cur:
            cur.execute(NAMES_SQL, {"emp_nos": sorted({p.emp_no for p in people})})
            names = {
                str(_get(r, "emp_no", 0)): str(_get(r, "name", 1) or "") for r in cur.fetchall()
            }
        people = [
            Person(p.emp_no, names.get(p.emp_no, ""), p.code, p.workspace, p.perspective)
            for p in people
        ]
    return people, {key: p.title for key, p in enabled.items()}


def self_status(
    conn, *, bot: str, workspace: str, slack_user: str, workspaces: list[str]
) -> list[tuple[str, str]]:
    """요청자 본인의 (워크스페이스, 판정 코드). 묻는 워크스페이스에서 사번을 찾고,
    VIPBot 이 연결된 워크스페이스마다 `may_use_bot` 으로 본다."""
    with conn.cursor() as cur:
        cur.execute(bot_access.IDENTITY_SQL, {"workspace": workspace, "slack_user": slack_user})
        rows = cur.fetchall()
    if len(rows) != 1:
        return [(workspace, bot_access.NO_IDENTITY)]
    emp_no = str(_get(rows[0], "emp_no", 0))
    decision = bot_access.decide_for_emp(conn, bot=bot, emp_no=emp_no)
    out = [("", decision.code)]  # 권한 판정(워크스페이스 무관)
    if not decision.allowed:
        return out
    with conn.cursor() as cur:
        cur.execute(IDENTITIES_SQL, {"workspaces": list(workspaces), "emp_nos": [emp_no]})
        mapped = [
            (str(_get(r, "workspace", 0)), str(_get(r, "slack_user", 1))) for r in cur.fetchall()
        ]
    for ws in workspaces:
        users = [u for w, u in mapped if w == ws]
        if not users:
            out.append((ws, bot_access.NO_IDENTITY))
            continue
        out.append(
            (ws, bot_access.may_use_bot(conn, bot=bot, workspace=ws, slack_user=users[0]).code)
        )
    return out


def roster_admin(conn, *, workspace: str, slack_user: str) -> bool:
    """이 Slack 사용자가 **타인 명단(이름·사번)** 을 볼 승인된 관리자인가.

    지금은 언제나 거짓이다 — 막는 쪽이 기본값(원칙 3). Slack 사용자 ↔ 명단 관리자의 정본이
    없다. 있는 것은 서로 다른 권한이다:

    - 콘솔 `console_user.role = 'admin'`: 콘솔 로그인 계정(이메일). Slack 사용자와 이어진
      정본 매핑이 없고, 콘솔 권한이 Slack 답변 권한을 뜻하지도 않는다
    - `EXEC_USERS`: 전 자료 통합조회. 인사·권한 명단 공개 승인이 아니다
    - `CHANNEL_ADMIN_USERS`·Slack 워크스페이스 관리자: 채널 관리 위임
    - `bot_access`: 봇 **사용** 권한. 명단 열람 권한이 아니다

    오너가 정본(예: 콘솔에서 관리하는 「명단 열람 관리자」 사번 목록)을 정하면 여기서만 읽는다.
    그 전까지 명단은 콘솔 > 사용자(관리자 로그인)에서 본다.
    """
    return False


# --- 실행 ---------------------------------------------------------------------


def _vip_workspaces(workspaces_fn: Callable[[str], list[str]] | None, bot: str) -> list[str]:
    if workspaces_fn is None:
        from .console.bot_identity import runtime_workspaces

        workspaces_fn = runtime_workspaces
    return list(workspaces_fn(bot))


def collect(
    query: OpsQuery,
    *,
    connect,
    now: datetime,
    workspaces_fn: Callable[[str], list[str]] | None = None,
) -> Facts:
    """정본을 읽는다. 어떤 실패도 「0명」 으로 접지 않고 `failures` 에 남긴다."""
    facts = Facts(meaning=query.meaning, as_of=now)
    bot = query.bot or "vipbot"
    try:
        facts.workspaces = _vip_workspaces(workspaces_fn, bot)
    except Exception as exc:  # noqa: BLE001 - 연결 목록을 못 읽었다 ≠ 연결 없음
        logger.info("ops_fact 연결 목록 조회 실패 err=%s", type(exc).__name__)
        facts.workspaces = None
        if query.meaning != GRANTED:  # 권한 부여 명단은 연결과 무관하다
            facts.fail(CONNECTION_UNKNOWN)
    try:
        with connect() as conn:
            if conn is None:
                facts.fail(DB_UNAVAILABLE)
            elif query.meaning == GRANTED:
                facts.people = granted(conn, bot=bot)
            elif query.meaning == USABLE_NOW:
                if facts.workspaces is not None:
                    facts.people = usable_now(conn, bot=bot, workspaces=facts.workspaces)
                    if not bot_access.source_channels(conn, bot=bot):
                        # 비었거나 못 읽었다 — `source_channels` 는 둘을 가르지 않는다.
                        # 어느 쪽이든 지금 VIPBot 은 답하지 않으므로 허용을 허용이라 하지 않는다.
                        facts.fail(SOURCES_UNCONFIRMED)
                        facts.people = [
                            Person(p.emp_no, p.name, "no_sources", p.workspace)
                            if p.code == bot_access.ALLOWED
                            else p
                            for p in facts.people
                        ]
            elif query.meaning == REPORT_RECIPIENT and facts.workspaces is not None:
                facts.people, facts.perspectives = report_recipients(
                    conn, workspaces=facts.workspaces
                )
    except Exception as exc:  # noqa: BLE001 - 고정 질의 실패는 「확인 불가」
        logger.warning("ops_fact 조회 실패 meaning=%s err=%s", query.meaning, type(exc).__name__)
        facts.fail(QUERY_FAILED)
        facts.people = []
    if any(p.code == bot_access.CHECK_FAILED for p in facts.people):
        facts.fail(bot_access.CHECK_FAILED)
    blocking = {DB_UNAVAILABLE, QUERY_FAILED}
    if query.meaning in (USABLE_NOW, REPORT_RECIPIENT):
        blocking.add(CONNECTION_UNKNOWN)
    if blocking & set(facts.failures):
        facts.result = RESULT_UNAVAILABLE
    elif facts.failures:
        facts.result = RESULT_PARTIAL
    return facts


def _stamp(now: datetime) -> str:
    return now.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")


def _label(code: str) -> str:
    return f"{CODE_LABELS.get(code, code)} `{code}`"


FAILURE_TEXT = {
    DB_UNAVAILABLE: "운영 DB 에 연결하지 못했습니다",
    QUERY_FAILED: "운영 DB 조회가 실패했습니다",
    CONNECTION_UNKNOWN: "VIPBot 워크스페이스 연결 상태를 확인하지 못했습니다",
    SOURCES_UNCONFIRMED: "VIP 근거 채널이 등록되지 않았거나 확인하지 못해, 지금은 누구도 VIPBot 답변을 받지 못합니다",
    bot_access.CHECK_FAILED: "일부 사람의 판정을 확인하지 못했습니다",
}

DISTINCTION = (
    "「권한이 부여된 사람」·「지금 VIPBot DM 을 쓸 수 있는 사람」·「VIPBot 보고 DM 수신자」는 "
    "서로 다른 명단입니다."
)
ROSTER_NOTICE = (
    "이름·사번 명단은 승인된 관리자에게만 DM 으로 보여 드립니다. "
    "관리자는 콘솔 > 사용자 화면에서 확인할 수 있습니다."
)
SOURCE_LINE = "출처: 운영 DB(bot_access·employee·user_identity·VIPBot 연결) — 조회 {stamp}"


def clarify_text(bot: str = "vipbot") -> str:
    name = bot_access.BOTS.get(bot, "VIP 봇").replace(" ", "")
    return clarify.ask(
        f"{DISTINCTION} 어느 기준인지 정하지 않고 하나를 골라 답하지 않습니다.",
        [f"{MEANING_TITLES[m]} — {MEANING_RULES[m]}" for m in MEANINGS],
        f"어느 명단이 필요한지 그 말로 다시 물어 주세요(예: 「{name} 권한이 부여된 사람은?」).",
    )


def _people_lines(people: list[Person], *, with_workspace: bool = False) -> list[str]:
    return [
        f"  - {p.name or '(이름 없음)'}({p.emp_no}) · {_label(p.code)}"
        + (f" · `{p.workspace}`" if with_workspace and p.workspace else "")
        for p in sorted(people, key=lambda x: (x.code != bot_access.ALLOWED, x.emp_no))
    ]


def render(
    facts: Facts,
    *,
    roster_visible: bool,
    own: list[tuple[str, str]] | None = None,
) -> str:
    """사람에게 보일 답. 명단은 `roster_visible` 일 때만, 아니면 인원 수와 본인 상태."""
    stamp = _stamp(facts.as_of)
    lines = [
        f"*{MEANING_TITLES[facts.meaning]}* — 조회 기준 {stamp}",
        f"기준: {MEANING_RULES[facts.meaning]}",
    ]
    if facts.result == RESULT_UNAVAILABLE:
        reasons = "; ".join(FAILURE_TEXT.get(c, c) for c in facts.failures)
        lines += [
            "",
            f"*지금 상태를 확인하지 못했습니다* — {reasons}. "
            "*0명이라는 뜻이 아닙니다.* 잠시 뒤 다시 물어 주시거나 전산팀에 알려 주세요.",
            f"(코드: {', '.join(facts.failures)})",
        ]
        return "\n".join(lines)
    lines.append("")
    allowed = [p for p in facts.people if p.code == bot_access.ALLOWED]
    if facts.meaning == USABLE_NOW:
        workspaces = facts.workspaces or []
        if not workspaces:
            lines.append(
                "VIPBot 이 검증·활성 상태로 연결된 워크스페이스가 없습니다(연결 기준: 콘솔 봇 연결)."
            )
        for ws in workspaces:
            mine = [p for p in facts.people if p.workspace == ws]
            ok = [p for p in mine if p.code == bot_access.ALLOWED]
            lines.append(f"• `{ws}` — 사용 가능 {len(ok)}명 / 권한 줄 {len(mine)}명")
            if roster_visible:
                lines += _people_lines(mine)
    elif facts.meaning == GRANTED:
        lines.append(
            f"• 유효한 권한 {len(allowed)}명 / 회수되지 않은 권한 줄 {len(facts.people)}명"
        )
        invalid = {}
        for p in facts.people:
            if p.code != bot_access.ALLOWED:
                invalid[p.code] = invalid.get(p.code, 0) + 1
        if invalid:
            lines.append(
                "  무효: " + ", ".join(f"{_label(c)} {n}명" for c, n in sorted(invalid.items()))
            )
        if roster_visible:
            lines += _people_lines(facts.people)
    else:
        if not facts.perspectives:
            lines.append("켜진 VIPBot 관점 보고가 없습니다(콘솔 > 관점 보고 정책).")
        for key, title in facts.perspectives.items():
            mine = [p for p in facts.people if p.perspective == key]
            ok = [p for p in mine if p.code == bot_access.ALLOWED]
            lines.append(f"• {title} — 지정 {len(mine)}명 / 그중 VIPBot 권한 유효 {len(ok)}명")
            if roster_visible:
                lines += _people_lines(mine, with_workspace=True)
        lines.append("_권한이 없는 수신자에게는 보내지 않습니다(보내는 순간 다시 판정)._")
    if facts.failures:
        lines.append(
            "_주의: "
            + "; ".join(FAILURE_TEXT.get(c, c) for c in facts.failures)
            + " — 실제 인원은 다를 수 있습니다._"
        )
    if own is not None:
        mine = (
            ", ".join((f"`{ws}` " if ws else "권한 ") + _label(code) for ws, code in own)
            or "확인 안 됨"
        )
        lines += ["", f"회원님 상태: {mine}"]
    if not roster_visible:
        lines += ["", ROSTER_NOTICE]
    lines += ["", f"_{DISTINCTION} 다른 기준이 필요하면 그 말로 다시 물어 주세요._"]
    lines.append(SOURCE_LINE.format(stamp=stamp))
    return "\n".join(lines)


def answer(
    question: str,
    *,
    connect,
    workspace: str,
    slack_user: str,
    current_bot: str,
    private_place: bool,
    now: datetime | None = None,
    workspaces_fn: Callable[[str], list[str]] | None = None,
    admin_check: Callable[..., bool] = roster_admin,
) -> str:
    """운영 사실 질의 한 건. TYBot·VIPBot 이 같은 함수를 부른다(봇별 런타임 없음)."""
    now = now or datetime.now(KST)
    query = parse(question, current_bot=current_bot) or OpsQuery(TOPIC_BOT_ACCESS)
    if query.topic == TOPIC_UNMANAGED_BOT:
        _log(query, RESULT_OK, 0, viewer="-")
        return (
            "TYBot 은 사람별 사용 권한(bot_access)으로 관리하는 봇이 아닙니다 — 따로 명단이 없습니다. "
            "자료는 질문한 사람의 채널 권한으로 걸러집니다. 사람별 권한으로 관리하는 봇은 "
            + ", ".join(bot_access.BOTS.values())
            + " 입니다."
        )
    if query.topic == TOPIC_CONNECTION:
        try:
            workspaces = _vip_workspaces(workspaces_fn, query.bot or "vipbot")
        except Exception as exc:  # noqa: BLE001
            logger.info("ops_fact 연결 목록 조회 실패 err=%s", type(exc).__name__)
            _log(query, RESULT_UNAVAILABLE, 0, viewer="-")
            return (
                f"VIPBot 워크스페이스 연결 상태를 확인하지 못했습니다(조회 {_stamp(now)}). "
                "연결이 없다는 뜻이 아닙니다. (코드: connection_unknown)"
            )
        _log(query, RESULT_OK, len(workspaces), viewer="-")
        listed = ", ".join(f"`{w}`" for w in workspaces) or "없음"
        return (
            f"*VIPBot 연결 워크스페이스* — 조회 기준 {_stamp(now)}\n"
            f"검증·활성 상태로 연결된 곳: {listed}\n"
            f"출처: 운영 DB(봇 연결 — 토큰은 읽지 않음) — 조회 {_stamp(now)}"
        )
    if not query.meaning:
        _log(query, RESULT_CLARIFY, 0, viewer="-")
        return clarify_text(query.bot or "vipbot")
    facts = collect(query, connect=connect, now=now, workspaces_fn=workspaces_fn)
    roster = False
    own = None
    if facts.result != RESULT_UNAVAILABLE:
        try:
            with connect() as conn:
                if conn is not None:
                    roster = (
                        private_place
                        and not query.self_only
                        and bool(admin_check(conn, workspace=workspace, slack_user=slack_user))
                    )
                    if not roster:
                        own = self_status(
                            conn,
                            bot=query.bot or "vipbot",
                            workspace=workspace,
                            slack_user=slack_user,
                            workspaces=facts.workspaces or [],
                        )
        except Exception as exc:  # noqa: BLE001 - 본인 상태 실패가 명단을 넓히지 않는다
            logger.info("ops_fact 본인 상태 조회 실패 err=%s", type(exc).__name__)
            roster = False
            own = [("", bot_access.CHECK_FAILED)]
    _log(
        query,
        facts.result,
        len(facts.people),
        viewer="admin" if roster else "self",
        failures=facts.failures,
    )
    return render(facts, roster_visible=roster, own=own)


def _log(query: OpsQuery, result: str, count: int, *, viewer: str, failures=()) -> None:
    """QA 지표 줄 — 개수와 고정 코드만."""
    logger.info(
        "ops_fact topic=%s bot=%s meaning=%s result=%s count=%d viewer=%s failures=%s",
        query.topic,
        query.bot or "-",
        query.meaning or "-",
        result,
        count,
        viewer,
        ",".join(failures) or "-",
    )


__all__ = [
    "GRANTED",
    "KIND",
    "MEANINGS",
    "REPORT_RECIPIENT",
    "USABLE_NOW",
    "Facts",
    "OpsQuery",
    "Person",
    "answer",
    "asks_ops_fact",
    "clarify_text",
    "collect",
    "granted",
    "mentions_bot",
    "parse",
    "render",
    "report_recipients",
    "roster_admin",
    "self_status",
    "usable_now",
]
