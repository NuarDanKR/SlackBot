"""조직장(TYBot)·관점(VIPBot) 보고 회차를 끝까지 돌리는 시험 대역.

`org_report.run_once` 가 실제로 내는 SQL 만 흉내 낸 작은 상태 DB 와 Slack 대역이다. 보고·전달
행이 회차를 넘어 남으므로 「월요일 실패 → 화요일 보충」, 「VIPBot 실패 → 다음 회차 조직장 보고」,
「두 번 돌아도 한 통」 을 그대로 재현한다. 사람 이름·실제 사번은 쓰지 않는다.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from tybot import bot_access
from tybot import channel_digest_batch as batch
from tybot import org_report as rep
from tybot import perspective_report as pr
from tybot.channel_digest import KST

TY = "TY"
#: 조직 — 팀 하나(기획팀)와 본부 하나(토목본부 + 하위 현장팀).
ORGS = {
    "ABB110": {"name": "기획팀", "kind": "team", "parent": "ABB100"},
    "ABB300": {"name": "토목본부", "kind": "hq", "parent": ""},
    "ABB340": {"name": "토목현장팀", "kind": "team", "parent": "ABB300"},
}
#: 채널 — 이름에서 조직 코드를 읽는다(`channels.parse`).
CHANNELS = {
    ("mgmt", "C110"): "#팀-기획_abb110-경영계획수립",
    ("mgmt", "C111"): "#팀-기획_abb110-인사",
    ("mgmt", "C340"): "#팀-토목현장_abb340-공정회의",
}


@dataclass
class Db:
    now: datetime
    report_policy: dict = field(default_factory=dict)
    view_policy: dict = field(default_factory=dict)
    designated: dict = field(default_factory=dict)  # perspective -> [emp]
    employees: dict = field(default_factory=dict)  # emp -> {org, position}
    identities: list = field(default_factory=list)  # (emp, ws, slack_user)
    digests: dict = field(default_factory=dict)  # id -> {table, ws, ch, period, sections, stale}
    runs: list = field(default_factory=list)  # {kind, state, started_at, since}
    reports: dict = field(default_factory=dict)
    deliveries: list = field(default_factory=list)
    grants: set = field(default_factory=set)  # vipbot 권한 있는 사번
    sources: set = field(default_factory=set)  # vipbot 근거 채널 (ws, ch)
    #: 근거 채널 등록 때 적힌 이름 (ws, ch) -> 이름. 없으면 빈 값.
    source_names: dict = field(default_factory=dict)
    #: 콘솔 워크스페이스 레지스트리 표시 이름 key -> label.
    workspaces: dict = field(default_factory=dict)
    #: 조직·채널 — 시험마다 바꿀 수 있다(기본은 위 상수).
    orgs: dict = field(default_factory=lambda: dict(ORGS))
    channels: dict = field(default_factory=lambda: dict(CHANNELS))
    log: list = field(default_factory=list)
    #: 감시 기록 (view, kind, period) -> 행. 콘솔 관리자 사번(TYBot DM 받는 사람).
    watch: dict = field(default_factory=dict)
    admins: set = field(default_factory=set)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    # --- 연결 흉내 ---------------------------------------------------------------
    def cursor(self):
        return _Cur(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    # --- 편의 -------------------------------------------------------------------
    def add_digest(self, kind: str, ws: str, ch: str, period: date, text: str, *, section="issues"):
        did = f"{kind}-{ws}-{ch}-{period.isoformat()}-{len(self.digests)}"
        ref = {
            "kind": "archive_line",
            "workspace": ws,
            "channel_id": ch,
            "document_path": f"workspaces/{ws}/channels/{ch}__x/raw/{period.isoformat()}.md",
            "line_no": 1,
        }
        self.digests[did] = {
            "table": "channel_day_digest" if kind == "daily" else "channel_week_digest",
            "ws": ws,
            "ch": ch,
            "period": period,
            "sections": {section: [{"text": text, "refs": [ref]}]},
            "stale": False,
        }
        return did

    def nightly(self, started_at: datetime, state: str = "done"):
        self.runs.append({"kind": "nightly", "state": state, "started_at": started_at})

    def statuses(self, channel: str | None = None) -> list[tuple[str, str, str]]:
        """(전달 경로, 사번, 상태) — 시험 판정용."""
        return [
            (d["channel"], d["emp"], d["status"])
            for d in self.deliveries
            if channel is None or d["channel"] == channel
        ]


class _Cur:
    def __init__(self, db: Db):
        self.db, self.rows, self.rowcount = db, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def execute(self, sql, params=()):
        db, flat = self.db, " ".join(sql.split())
        db.log.append(flat)
        self.rows, self.rowcount = [], 0
        if flat.startswith("SELECT kind, enabled, local_time, weekday,") and flat.endswith(
            "FROM report_policy"
        ):
            self.rows = [{"kind": k, **v} for k, v in db.report_policy.items()]
        elif flat.startswith(
            "SELECT perspective, enabled, kinds, updated_at FROM perspective_policy"
        ):
            self.rows = [{"perspective": k, **v} for k, v in db.view_policy.items()]
        elif flat.startswith("SELECT DISTINCT workspace, channel_id FROM archive_channel_mode"):
            self.rows = [{"workspace": w, "channel_id": c} for w, c in db.channels]
        elif "FROM org_unit o JOIN employee e" in flat and "WHERE o.code = %s" in flat:
            position, org, _company, wss = params
            self.rows = [  # ORDER BY e.emp_no, i.workspace
                {"emp_no": emp, "workspace": ws, "slack_user": su}
                for emp, e in sorted(db.employees.items())
                if e["org"] == org and e["position"] == position and org in db.orgs
                for (ie, ws, su) in sorted(db.identities)
                if ie == emp and ws in wss
            ]
        elif "FROM org_unit o JOIN employee e" in flat:
            position, kinds, _company = params
            self.rows = [  # ORDER BY o.code, e.emp_no, i.workspace
                {"code": code, "name": o["name"], "kind": o["kind"], "emp_no": emp,
                 "workspace": ws, "slack_user": su}
                for code, o in sorted(db.orgs.items())
                if o["kind"] in kinds
                for emp, e in sorted(db.employees.items())
                if e["org"] == code and e["position"] == position
                for (ie, ws, su) in sorted(db.identities)
                if ie == emp
            ]
        elif "FROM bot_access a" in flat and "JOIN user_identity i" in flat:
            _bot, wss = params  # VIPBot 사용 권한자 전원(exec_teams)
            self.rows = [
                {"emp_no": emp, "workspace": ws, "slack_user": su}
                for emp in sorted(db.grants)
                if emp in db.employees
                for (ie, ws, su) in sorted(db.identities)
                if ie == emp and ws in wss
            ]
        elif "FROM perspective_recipient r" in flat:
            key, wss = params
            self.rows = [
                {"emp_no": emp, "workspace": ws, "slack_user": su}
                for emp in sorted(db.designated.get(key, []))
                for (ie, ws, su) in sorted(db.identities)
                if ie == emp and ws in wss
            ]
        elif flat.startswith("SELECT code, name FROM org_unit WHERE code = ANY"):
            self.rows = [{"code": c, "name": db.orgs[c]["name"]} for c in params[0] if c in db.orgs]
        elif flat.startswith("WITH RECURSIVE tree"):
            root = params[0]
            out, stack = set(), [root] if root in db.orgs else []
            while stack:
                code = stack.pop()
                out.add(code)
                stack.extend(c for c, o in db.orgs.items() if o["parent"] == code and c not in out)
            self.rows = [{"code": c} for c in sorted(out)]
        elif "SELECT id, workspace, channel_id, sections FROM channel_" in flat:
            table = "channel_day_digest" if "channel_day_digest" in flat else "channel_week_digest"
            start, wss, chs = params
            keys = set(zip(wss, chs, strict=True))
            self.rows = [
                {"id": i, "workspace": d["ws"], "channel_id": d["ch"], "sections": d["sections"]}
                for i, d in db.digests.items()
                if d["table"] == table
                and d["period"] == start
                and not d["stale"]
                and (d["ws"], d["ch"]) in keys
            ]
        elif flat.startswith("SELECT id FROM channel_") and "id = ANY" in flat:
            self.rows = [
                {"id": i} for i in params[0] if i in db.digests and not db.digests[i]["stale"]
            ]
        elif flat.startswith("INSERT INTO org_report ("):
            rid, org, kind, start, rev, blocks, _c, _n = params
            if rid not in db.reports:
                import json

                db.reports[rid] = {
                    "org_code": org,
                    "kind": kind,
                    "period_start": start,
                    "report_revision": rev,
                    "blocks": json.loads(blocks),
                }
                self.rowcount = 1
        elif flat.startswith(
            "SELECT d.id, d.report_id, d.status, d.error_code FROM org_report_delivery"
        ):
            org, kind, start, channel, emp, ws = params
            self.rows = [
                {
                    "id": d["id"],
                    "report_id": d["report_id"],
                    "status": d["status"],
                    "error_code": d["error_code"],
                }
                for d in db.deliveries
                if d["channel"] == channel
                and d["emp"] == emp
                and d["workspace"] == ws
                and db.reports[d["report_id"]]["org_code"] == org
                and db.reports[d["report_id"]]["kind"] == kind
                and db.reports[d["report_id"]]["period_start"] == start
            ]
        elif flat.startswith("UPDATE org_report_delivery SET status = 'cancelled'"):
            for d in db.deliveries:
                if d["id"] in params[0] and d["status"] == "queued":
                    d.update(status="cancelled", error_code="superseded")
                    self.rowcount += 1
        elif flat.startswith("INSERT INTO org_report_delivery"):
            rid, channel, emp, ws, su = params
            if not any(
                d["report_id"] == rid
                and d["channel"] == channel
                and d["emp"] == emp
                and d["workspace"] == ws
                for d in db.deliveries
            ):
                db.deliveries.append(
                    {
                        "id": next(db._ids),
                        "report_id": rid,
                        "channel": channel,
                        "emp": emp,
                        "workspace": ws,
                        "slack_user": su,
                        "status": "queued",
                        "attempts": 0,
                        "error_code": "",
                        "next_attempt_at": db.now,
                        "shown": 0,
                    }
                )
                self.rowcount = 1
        elif "WHERE d.status = 'queued' AND d.channel =" in flat:
            channel = "slack" if "d.channel = 'slack'" in flat else params[0]
            rows = []
            for d in db.deliveries:
                if (
                    d["status"] != "queued"
                    or d["channel"] != channel
                    or d["next_attempt_at"] > db.now
                ):
                    continue
                r = db.reports[d["report_id"]]
                rows.append(
                    {
                        "id": d["id"],
                        "workspace": d["workspace"],
                        "slack_user": d["slack_user"],
                        "attempts": d["attempts"],
                        "org_code": r["org_code"],
                        "kind": r["kind"],
                        "period_start": r["period_start"],
                        "blocks": r["blocks"],
                        "report_revision": r["report_revision"],
                        "org_name": (db.orgs.get(r["org_code"]) or {}).get("name"),
                    }
                )
            self.rows = rows
        elif flat.startswith("UPDATE org_report_delivery SET status = %s, attempts = attempts + 1"):
            status, code, shown, _s, retry_at, did = params
            for d in db.deliveries:
                if d["id"] == did:
                    d.update(
                        status=status,
                        error_code=code,
                        shown=shown,
                        attempts=d["attempts"] + 1,
                        next_attempt_at=retry_at,
                    )
        elif flat.startswith("SELECT state FROM digest_run WHERE kind = 'nightly'"):
            self.rows = [
                {"state": r["state"]}
                for r in reversed(db.runs)
                if r["kind"] == "nightly" and r["started_at"] >= params[0]
            ]
        # --- 단계 현황(report_funnel) -------------------------------------------
        elif flat.startswith("SELECT code, name, kind, parent_code FROM org_unit"):
            self.rows = [
                {"code": c, "name": o["name"], "kind": o["kind"], "parent_code": o["parent"] or None}
                for c, o in db.orgs.items()
                if o.get("active", True) and o.get("company", TY) == TY
            ]
        elif flat.startswith("SELECT workspace, channel_id, channel_name FROM bot_source_channel"):
            self.rows = [
                {"workspace": w, "channel_id": c, "channel_name": db.source_names.get((w, c), "")}
                for w, c in sorted(db.sources)
            ]
        elif flat == "SELECT key, label FROM workspace":
            self.rows = [{"key": k, "label": v} for k, v in db.workspaces.items()]
        elif flat.startswith("SELECT sent_units FROM org_report_delivery"):
            self.rows = [
                {"sent_units": list(d.get("sent_units") or [])}
                for d in db.deliveries
                if d["id"] == params[0]
            ]
        elif flat.startswith("UPDATE org_report_delivery SET next_attempt_at = now() +"):
            for d in db.deliveries:
                if d["id"] == params[0]:
                    d["next_attempt_at"] = db.now + timedelta(minutes=15)
                    self.rowcount = 1
        elif flat.startswith("UPDATE org_report_delivery SET sent_units = sent_units ||"):
            for d in db.deliveries:
                if d["id"] == params[1]:
                    d["sent_units"] = list(d.get("sent_units") or []) + list(params[0])
                    self.rowcount = 1
        elif flat.startswith("SELECT code, parent_code FROM org_unit"):
            self.rows = [{"code": c, "parent_code": o["parent"]} for c, o in db.orgs.items()]
        elif flat.startswith("SELECT o.code, count(e.emp_no) AS managers"):
            position, kinds, _company = params
            self.rows = []
            for code, o in db.orgs.items():
                if o["kind"] not in kinds:
                    continue
                emps = [e for e, v in db.employees.items()
                        if v["org"] == code and v["position"] == position]
                mapped = {i[0] for i in db.identities}
                self.rows.append({"code": code, "managers": len(emps),
                                  "unmapped": sum(1 for e in emps if e not in mapped)})
        elif flat.startswith("SELECT workspace, channel_id FROM channel_"):
            table = "channel_day_digest" if "channel_day_digest" in flat else "channel_week_digest"
            self.rows = [
                {"workspace": d["ws"], "channel_id": d["ch"]}
                for d in db.digests.values()
                if d["table"] == table and d["period"] == params[0] and not d["stale"]
            ]
        elif flat.startswith("SELECT r.org_code, d.channel, d.status, d.error_code, count(*)"):
            kind, start = params
            bag: dict = {}
            for d in db.deliveries:
                r = db.reports[d["report_id"]]
                if r["kind"] == kind and r["period_start"] == start:
                    key = (r["org_code"], d["channel"], d["status"], d["error_code"])
                    bag[key] = bag.get(key, 0) + 1
            self.rows = [
                {"org_code": k[0], "channel": k[1], "status": k[2], "error_code": k[3], "n": n}
                for k, n in bag.items()
            ]
        elif flat.startswith("SELECT state FROM digest_run WHERE kind = 'report_day'"):
            self.rows = [{"state": "done"}]  # 대역의 일일 확정은 언제나 끝나 있다
        elif flat.startswith("SELECT i.emp_no, e.active FROM user_identity i"):
            ws, su = params
            self.rows = [
                {"emp_no": emp, "active": (db.employees.get(emp) or {}).get("active", True)
                 if emp in db.employees else None}
                for emp, w, s in db.identities
                if w == ws and s == su
            ]
        elif "FROM perspective_summary" in flat:
            self.rows = []
        # --- 팀별 중요사항 감시·보충(exec_team_watch) -------------------------------
        elif flat.startswith(
            "SELECT id, item_count, channel_count, created_at FROM org_report WHERE org_code = %s"
        ):
            org, kind, start = params
            self.rows = [
                {
                    "id": rid,
                    "item_count": sum(len(b.get("items") or ()) for b in r["blocks"]),
                    "channel_count": len(r["blocks"]),
                    "created_at": db.now,
                }
                for rid, r in db.reports.items()
                if r["org_code"] == org and r["kind"] == kind and r["period_start"] == start
            ]
        elif flat.startswith("SELECT d.status, d.error_code, count(*) AS n FROM org_report_delivery"):
            org, kind, start, channel = params
            bag: dict = {}
            for d in db.deliveries:
                r = db.reports[d["report_id"]]
                if (r["org_code"], r["kind"], r["period_start"], d["channel"]) == (
                    org, kind, start, channel
                ):
                    key = (d["status"], d["error_code"])
                    bag[key] = bag.get(key, 0) + 1
            self.rows = [{"status": k[0], "error_code": k[1], "n": n} for k, n in bag.items()]
        elif flat.startswith("INSERT INTO report_watch"):
            view_, kind, start, codes, counts = params
            import json

            row = db.watch.setdefault(
                (view_, kind, start), {"alerted_codes": [], "alerted_at": None, "alert_result": ""}
            )
            row.update(codes=list(codes), counts=json.loads(counts), checked_at=db.now)
            self.rows = [{"alerted_codes": list(row["alerted_codes"])}]
        elif flat.startswith("UPDATE report_watch SET alerted_codes"):
            ok, codes, _ok, result, view_, kind, start = params
            row = db.watch[(view_, kind, start)]
            if ok:
                row["alerted_codes"] = sorted(set(row["alerted_codes"]) | set(codes))
                row["alerted_at"] = db.now
            row["alert_result"] = result
        elif flat.startswith("SELECT codes, counts, checked_at, alerted_codes"):
            got = db.watch.get(tuple(params))
            self.rows = [dict(got)] if got else []
        elif "FROM console_user u" in flat and "u.role = 'admin'" in flat:
            (wss,) = params
            self.rows = []
            for emp in sorted(db.admins):  # DISTINCT ON (u.email) — 사람마다 첫 매핑 하나
                got = [(ws, su) for ie, ws, su in sorted(db.identities) if ie == emp and ws in wss]
                if got:
                    self.rows.append({"workspace": got[0][0], "slack_user": got[0][1]})
        elif flat.startswith("SELECT kind, actor, state, error_code, made, rejected"):
            self.rows = [
                {"kind": r["kind"], "actor": r.get("actor", "timer"), "state": r["state"],
                 "error_code": "", "made": 0, "rejected": {}, "deferred_budget": 0,
                 "skipped_over_cap": 0, "started_at": r["started_at"], "finished_at": None}
                for r in reversed(db.runs)
                if params[0] <= r["started_at"] < params[1]
            ]
        elif flat.startswith("SELECT count(DISTINCT a.emp_no) AS n FROM bot_access a"):
            self.rows = [{"n": len([e for e in db.grants if e in db.employees])}]
        else:
            raise AssertionError(f"대역이 모르는 SQL: {flat[:120]}")


class Slack:
    """Slack 대역. `member` 는 받는 사람이 속한 채널, `fail` 은 chat_postMessage 오류 코드.

    `canvas` 가 거짓(기본)이면 Canvas 를 만들 수 없는 워크스페이스다(`canvas_disabled`) — 팀별
    중요사항은 표 메시지 대체 경로로 간다. 참이면 만든 Canvas 를 `canvases` 에, 권한을 `grants` 에 남긴다.
    """

    def __init__(
        self,
        member=("C110", "C111", "C340"),
        fail: str = "",
        reject_blocks: str = "",
        *,
        canvas: bool = False,
        grant_fail: str = "",
    ):
        self.member, self.fail, self.posts = set(member), fail, []
        #: 블록을 실은 글마다 (DM, blocks) — 표 블록 검사용. `reject_blocks` 는 표를 거절하는 오류 코드.
        self.blocks: list[tuple[str, list]] = []
        self.reject_blocks = reject_blocks
        self.canvas, self.grant_fail = canvas, grant_fail
        #: 만든 Canvas — {"id", "title", "markdown"}
        self.canvases: list[dict] = []
        #: (canvas_id, user_id)
        self.grants: list[tuple[str, str]] = []

    @staticmethod
    def _error(code: str):
        err = RuntimeError("slack")
        err.response = {"error": code}
        return err

    def canvases_create(self, title, document_content):
        if not self.canvas:
            raise self._error("canvas_disabled")
        cid = f"F{len(self.canvases) + 1:03d}"
        self.canvases.append(
            {"id": cid, "title": title, "markdown": document_content["markdown"]}
        )
        return {"canvas_id": cid}

    def files_info(self, file):
        return {"file": {"id": file, "permalink": f"https://slack.example/docs/{file}"}}

    def canvases_access_set(self, canvas_id, access_level, user_ids=None, channel_ids=None):
        if self.grant_fail:
            raise self._error(self.grant_fail)
        assert access_level == "read" and not channel_ids
        for user in user_ids or ():
            self.grants.append((canvas_id, user))

    def users_conversations(self, **kw):
        return {"channels": [{"id": c} for c in sorted(self.member)], "response_metadata": {}}

    def conversations_open(self, users):
        return {"channel": {"id": f"D-{users}"}}

    def chat_postMessage(self, channel, text, **kw):
        if self.fail:
            err = RuntimeError("slack")
            err.response = {"error": self.fail}
            raise err
        if kw.get("blocks") and self.reject_blocks:
            err = RuntimeError("slack")
            err.response = {"error": self.reject_blocks}
            raise err
        self.posts.append((channel, text))
        if kw.get("blocks"):
            self.blocks.append((channel, kw["blocks"]))


def install(monkeypatch, db: Db) -> None:
    """채널 이름·VIPBot 권한 판정을 대역 DB 에 묶는다."""
    monkeypatch.setattr(rep, "channel_name", lambda root, ws, ch: db.channels.get((ws, ch), ""))
    monkeypatch.setattr(batch, "active_channels", lambda conn: sorted(db.channels))

    def decide(conn, *, bot, emp_no):
        ok = emp_no in db.grants
        return bot_access.Decision(ok, "allowed" if ok else "no_grant", emp_no)

    def may_use(conn, *, bot, workspace, slack_user):
        emp = next((e for e, w, s in db.identities if w == workspace and s == slack_user), None)
        if emp is None:
            return bot_access.Decision(False, "no_identity")
        return decide(conn, bot=bot, emp_no=emp)

    monkeypatch.setattr(bot_access, "decide_for_emp", decide)
    monkeypatch.setattr(bot_access, "may_use_bot", may_use)
    monkeypatch.setattr(bot_access, "source_channels", lambda conn, *, bot: frozenset(db.sources))
    # 관점 머리 요약(LLM)은 이 시험의 범위가 아니다 — 없으면 조립만 간다(B-110 조건 5).
    monkeypatch.setattr(pr, "make_summarizer", lambda *a, **k: None)


def policy(enabled: bool, local: time, weekday=None, updated_at=None, weekdays=None) -> dict:
    return {
        "enabled": enabled,
        "local_time": local,
        "weekday": weekday,
        "weekdays": weekdays,
        "updated_at": updated_at or datetime(2026, 1, 1, tzinfo=KST),
    }


def view(enabled: bool, kinds, updated_at=None) -> dict:
    return {
        "enabled": enabled,
        "kinds": list(kinds),
        "updated_at": updated_at or datetime(2026, 1, 1, tzinfo=KST),
    }


def tick(db: Db, at: datetime, *, tybot: dict, vip: dict) -> dict:
    """타이머(5분) 한 회차."""
    db.now = at
    return rep.run_once(db, "/archive", at, clients=tybot, vip_clients=vip)


def later(at: datetime, minutes: int) -> datetime:
    return at + timedelta(minutes=minutes)
