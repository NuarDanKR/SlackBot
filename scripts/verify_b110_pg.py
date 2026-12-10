"""B-110 scenarios against a disposable PostgreSQL (localhost, PG_DISPOSABLE_PORT, default 55499).

    python scripts/verify_b110_pg.py <repo_root>   (개발 PC 폐기용 DB 전용 — scripts/pg_disposable.py)
Creates fresh DB b110scen, applies schemas up to org_report, inserts a pre-existing
org_report_delivery row, applies perspective schema (constraint swap), re-applies, then runs:
recipients(CEO/CFO/HQ), VIP revoke, source-channel revoke, duplicate plan, stale digest,
budget-exhausted fallback, DM failure + retry.
"""

import json
import sys
from datetime import date, datetime
from pathlib import Path

REPO = Path(sys.argv[1])
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).parent))

import pg_disposable as pg_harness  # noqa: E402
import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

DB = "b110scen"
URL = f"postgresql://postgres@localhost:{pg_harness.PORT}/{DB}"
WEEK = date(2026, 11, 30)
NOW = datetime(2026, 12, 7, 8, 0)
results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def apply_files(files):
    bad = []
    for name in files:
        r = pg_harness.psql(DB, "-f", str(REPO / "deploy/sql" / name))
        if r.returncode != 0:
            bad.append((name, (r.stderr or "").strip().splitlines()[-1:]))
    return bad


def main():
    pg_harness.psql("postgres", "-c", f"DROP DATABASE IF EXISTS {DB}")
    pg_harness.psql("postgres", "-c", f"CREATE DATABASE {DB}")
    for role in ("tyslackai", "tybot_vision", "tybot_vipbot", "tybot_vipbot_definer", "tybot"):
        pg_harness.psql(
            DB,
            "-c",
            f"DO $$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{role}') "
            f"THEN CREATE ROLE {role} NOLOGIN; END IF; END$$",
        )
    import re

    text = (REPO / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    block = text[text.index("FILES=(") : text.index("\n)\n", text.index("FILES=("))]
    files = [f for f in re.findall(r"^\s+([\w.-]+\.sql)", block, re.M) if "embedding" not in f]
    cut = files.index("perspective_report_schema.sql")
    bad = apply_files(files[:cut])
    ok("schema up to org_report applies", not bad, str(bad))

    with psycopg.connect(URL, row_factory=dict_row, autocommit=False) as c:
        c.execute(
            "INSERT INTO org_report (id, org_code, kind, period_start, report_revision, blocks)"
            " VALUES ('old1', 'ABB110', 'weekly', '2026-11-23', 'r', '[]')"
        )
        c.execute(
            "INSERT INTO org_report_delivery (report_id, channel, recipient_emp_no, workspace, slack_user, status)"
            " VALUES ('old1', 'slack', 'T1', 'mgmt', 'U9', 'sent')"
        )
        c.commit()
    bad = apply_files(files[cut:])
    ok("perspective schema applies over existing delivery rows", not bad, str(bad))
    bad = apply_files(files)
    ok("full re-apply is idempotent", not bad, str(bad))
    with psycopg.connect(URL, row_factory=dict_row) as c:
        n = c.execute(
            "SELECT count(*) AS n FROM org_report_delivery WHERE report_id='old1' AND status='sent'"
        ).fetchone()["n"]
        ok("existing delivery survives constraint swap", n == 1)
        try:
            c.execute(
                "INSERT INTO org_report_delivery (report_id, channel, recipient_emp_no, workspace, slack_user)"
                " VALUES ('old1', 'fax', 'X', 'w', 'u')"
            )
            ok("bad channel rejected", False)
        except psycopg.errors.CheckViolation:
            c.rollback()
            ok("bad channel rejected", True)
        pol = c.execute(
            "SELECT perspective, enabled, kinds FROM perspective_policy ORDER BY 1"
        ).fetchall()
        ok(
            "policy rows default off",
            [(r["perspective"], r["enabled"]) for r in pol]
            == [("ceo", False), ("cfo", False), ("hq_head", False)],
        )

    seed()
    scenarios()
    print(f"\n{sum(1 for _, g, _ in results if g)}/{len(results)} passed")
    return 0 if all(g for _, g, _ in results) else 1


def seed():
    with psycopg.connect(URL, row_factory=dict_row) as c:
        orgs = [
            ("ABB100", "경영본부", "hq", None),
            ("ABB110", "기획팀", "team", "ABB100"),
            ("ABB210", "회계팀", "team", "ABB100"),
            ("ABB1600", "법무실", "hq", None),
            ("ABB270", "법무팀", "team", "ABB1600"),
            ("ABB300", "토목본부", "hq", None),
            ("ABB340", "토목현장관리팀", "team", "ABB300"),
            ("ABB500", "건축본부", "hq", None),
            ("ABB540", "건축현장관리팀", "team", "ABB500"),
        ]
        for code, name, kind, parent in orgs:
            c.execute(
                "INSERT INTO org_unit (code, name, kind, parent_code, active, company_code)"
                " VALUES (%s,%s,%s,%s,true,'TY')",
                (code, name, kind, parent),
            )
        emps = [
            ("CEO1", "ABB100", "임원"),
            ("CFO1", "ABB100", "임원"),
            ("H300", "ABB300", "공통"),
            ("H500", "ABB500", "공통"),
        ]
        for emp, org, pos in emps:
            c.execute(
                "INSERT INTO employee (emp_no, name, org_code, position, active) VALUES (%s,'x',%s,%s,true)",
                (emp, org, pos),
            )
            c.execute(
                "INSERT INTO user_identity (emp_no, workspace, slack_user, verified_by) VALUES (%s,'exec',%s,'manual')",
                (emp, "U" + emp),
            )
            c.execute(
                "INSERT INTO bot_access (bot, emp_no, reason, granted_by) VALUES ('vipbot',%s,'t','t')",
                (emp,),
            )
        for ch in ("C00000110", "C00000210", "C00000270", "C00000340", "C00000540"):
            c.execute(
                "INSERT INTO bot_source_channel (bot, workspace, channel_id, reason, added_by)"
                " VALUES ('vipbot','mgmt',%s,'t','t')",
                (ch,),
            )
            sections = {
                "risks": [
                    {
                        "text": f"{ch} 공사비 12억원 위험",
                        "refs": [
                            {
                                "kind": "archive_line",
                                "document_path": f"workspaces/mgmt/channels/{ch}/raw/2026-12-01.md",
                            }
                        ],
                    }
                ],
                "achievements": [
                    {
                        "text": f"{ch} 3건 완료",
                        "refs": [
                            {
                                "kind": "archive_line",
                                "document_path": f"workspaces/mgmt/channels/{ch}/raw/2026-12-02.md",
                            }
                        ],
                    }
                ],
            }
            c.execute(
                "INSERT INTO channel_week_digest (id, workspace, channel_id, week_start, revision, body,"
                " source_files, model, provider, prompt_revision, sections)"
                " VALUES (%s,'mgmt',%s,%s,'r','b','[]','m','p','v',%s::jsonb)",
                (f"w-{ch}", ch, WEEK, json.dumps(sections, ensure_ascii=False)),
            )
        c.execute(
            "INSERT INTO perspective_recipient (perspective, emp_no, updated_by) VALUES ('ceo','CEO1','t'),"
            " ('cfo','CFO1','t')"
        )
        c.execute("UPDATE perspective_policy SET enabled = true, kinds = ARRAY['weekly']")
        c.commit()


class Client:
    def __init__(self, fail_first=0):
        self.posts, self.fail = [], fail_first

    def conversations_open(self, users):
        return {"channel": {"id": "D" + users}}

    def chat_postMessage(self, **kw):
        if self.fail:
            self.fail -= 1
            from slack_sdk.errors import SlackApiError

            raise SlackApiError("ratelimited", {"ok": False, "error": "ratelimited"})
        self.posts.append(kw)


class Router:
    def __init__(self):
        self.calls = 0

    def complete(self, messages, **kw):
        from tybot.gateway.base import LLMResponse

        self.calls += 1
        body = messages[-1].content
        hit = next(ln for ln in body.splitlines() if "공사비" in ln)
        ref = hit.split("]")[0].lstrip("[")
        first = hit.split("(")[1].split(" ·")[0]
        return LLMResponse(
            json.dumps(
                {
                    "lines": [
                        {"text": f"{first} 공사비 12억원 위험", "items": [ref]},
                        {"text": "15억원 손실 확정", "items": [ref]},
                    ]
                },
                ensure_ascii=False,
            ),
            kw["model"],
            "anthropic",
            100,
            50,
            0.001,
        )


def scenarios():
    from tybot import org_report as rep
    from tybot import perspective_report as pr

    channels = [
        rep.OrgChannel("mgmt", ch, "#x", org)
        for ch, org in (
            ("C00000110", "ABB110"),
            ("C00000210", "ABB210"),
            ("C00000270", "ABB270"),
            ("C00000340", "ABB340"),
            ("C00000540", "ABB540"),
        )
    ]
    rep.org_channels = lambda conn, root, active: channels  # 아카이브 파일 대신 이름 매핑만 고정

    router = Router()
    with psycopg.connect(URL, row_factory=dict_row) as c:
        counts = {}
        summ = pr.make_summarizer(c, NOW, counts, router_factory=lambda: router)
        policy = pr.load_policy(c)
        pr.plan(
            c,
            "/a",
            "weekly",
            WEEK,
            vip_workspaces=["exec"],
            policy=policy,
            active=[],
            summarizer=summ,
        )
        rows = c.execute(
            "SELECT r.org_code, d.recipient_emp_no FROM org_report r JOIN org_report_delivery d"
            " ON d.report_id = r.id WHERE d.channel='vipbot' ORDER BY 1,2"
        ).fetchall()
        got = [(r["org_code"], r["recipient_emp_no"]) for r in rows]
        ok(
            "CEO/CFO/HQ recipients",
            got
            == [
                ("view:ceo", "CEO1"),
                ("view:cfo", "CFO1"),
                ("view:hq_head:ABB300", "H300"),
                ("view:hq_head:ABB500", "H500"),
            ],
            str(got),
        )
        ok(
            "summaries generated once per report",
            counts.get("ok") == 4 and router.calls == 4,
            str(counts),
        )
        drop = c.execute("SELECT sum(dropped) AS n FROM perspective_summary").fetchone()["n"]
        ok("guard dropped invented number line in each", int(drop) == 4, str(drop))
        spent = c.execute(
            "SELECT pool, sum(cost_usd) AS s FROM model_budget_ledger GROUP BY pool"
        ).fetchall()
        ok(
            "spend recorded in report pool only",
            [r["pool"] for r in spent] == ["report"],
            str(spent),
        )

        counts2 = {}
        summ2 = pr.make_summarizer(c, NOW, counts2, router_factory=lambda: router)
        s2 = pr.plan(
            c,
            "/a",
            "weekly",
            WEEK,
            vip_workspaces=["exec"],
            policy=policy,
            active=[],
            summarizer=summ2,
        )
        ok(
            "duplicate plan: no new reports/deliveries/model calls",
            s2.reports == 0
            and s2.deliveries == 0
            and router.calls == 4
            and counts2 == {"cached": 4},
            f"{s2.to_json()} {counts2}",
        )

        # VIPBot 권한 회수(CFO) · 근거 채널 회수(법무 C00000270) · stale(토목 C00000340) · DM 실패 1회(CEO)
        c.execute(
            "UPDATE bot_access SET revoked_at = now(), revoked_by='t', revoke_reason='t' WHERE emp_no='CFO1'"
        )
        c.execute(
            "UPDATE bot_source_channel SET removed_at = now(), removed_by='t', remove_reason='t'"
            " WHERE channel_id='C00000270'"
        )
        c.execute("UPDATE channel_week_digest SET stale_at = now() WHERE channel_id='C00000340'")
        c.commit()
        client = Client(fail_first=1)
        st = pr.send_due(c, {"exec": client}, now=NOW)
        rows = {
            r["org_code"]: r
            for r in c.execute(
                "SELECT r.org_code, d.status, d.error_code, d.attempts, d.shown_channels FROM org_report_delivery d"
                " JOIN org_report r ON r.id=d.report_id WHERE d.channel='vipbot'"
            ).fetchall()
        }
        ok(
            "VIPBot revoked recipient gets nothing (permanent)",
            rows["view:cfo"]["status"] == "failed" and rows["view:cfo"]["error_code"] == "no_grant",
            str(rows["view:cfo"]),
        )
        ok(
            "stale-only HQ report goes empty",
            rows["view:hq_head:ABB300"]["status"] == "empty",
            str(rows["view:hq_head:ABB300"]),
        )
        ok(
            "DM failure is queued for retry",
            rows["view:ceo"]["status"] == "queued"
            and rows["view:ceo"]["error_code"] == "ratelimited",
            str(rows["view:ceo"]),
        )
        ok(
            "other HQ report sent with summary",
            rows["view:hq_head:ABB500"]["status"] == "sent"
            and any("*핵심 요약*" in p["text"] and "15억원" not in p["text"] for p in client.posts),
            str(st.to_json()),
        )

        c.execute("UPDATE org_report_delivery SET next_attempt_at = now() WHERE status='queued'")
        c.commit()
        client2 = Client()
        pr.send_due(c, {"exec": client2}, now=NOW)
        text = client2.posts[0]["text"] if client2.posts else ""
        ok("retry sends CEO report", len(client2.posts) == 1, str(len(client2.posts)))
        ok(
            "revoked source channel (법무) absent from body and summary",
            "C00000270" not in text and "법무팀" not in text,
            text[:300],
        )

        # 예산 소진 fallback: 새 기간, report 상한 0
        c.execute(
            "INSERT INTO model_budget_policy (pool, daily_cap_usd, updated_by, reason) VALUES ('report', 0, 't', 't')"
            " ON CONFLICT (pool) DO UPDATE SET daily_cap_usd = 0"
        )
        nxt = date(2026, 12, 7)
        for ch in ("C00000110",):
            c.execute(
                "INSERT INTO channel_week_digest (id, workspace, channel_id, week_start, revision, body,"
                " source_files, model, provider, prompt_revision, sections)"
                " VALUES (%s,'mgmt',%s,%s,'r','b','[]','m','p','v',%s::jsonb)",
                (
                    f"w2-{ch}",
                    ch,
                    nxt,
                    json.dumps(
                        {"risks": [{"text": "새 위험", "refs": [{"kind": "archive_line"}]}]},
                        ensure_ascii=False,
                    ),
                ),
            )
        c.commit()
        counts3 = {}
        summ3 = pr.make_summarizer(c, NOW, counts3, router_factory=lambda: router)
        pr.plan(
            c,
            "/a",
            "weekly",
            nxt,
            vip_workspaces=["exec"],
            policy={"ceo": {"enabled": True, "kinds": ["weekly"]}},
            active=[],
            summarizer=summ3,
        )
        ok(
            "budget exhausted defers summary, no call",
            counts3 == {"budget_deferred": 1} and router.calls == 4,
            str(counts3),
        )
        client3 = Client()
        pr.send_due(c, {"exec": client3}, now=NOW)
        text3 = client3.posts[0]["text"] if client3.posts else ""
        ok(
            "fallback: assembled report sent without summary",
            "새 위험" in text3 and "*핵심 요약*" not in text3,
            text3[:200],
        )


if __name__ == "__main__":
    raise SystemExit(main())
