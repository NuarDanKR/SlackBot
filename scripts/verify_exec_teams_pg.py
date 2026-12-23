"""VIPBot 팀별 중요사항(exec_teams) — 폐기용 PostgreSQL 검증 (2026-12-23).

    python scripts/verify_exec_teams_pg.py <repo_root>   (개발 PC 폐기용 DB 전용 — scripts/pg_disposable.py)

1. 업그레이드: 앞 판 perspective_report_schema.sql(이 기능 전 커밋 2eb98e5c 판을 git 에서 꺼낸다)을 먼저
   적용하고 정책·전달 행을 만든 뒤 새 판을 적용한다. 기존 켜짐 보존·exec_teams 기본 꺼짐·
   sent_units 기본값·재적용(exec_teams 행·수신자가 있는 상태) 확인
2. 실제 SQL 로 계획 → 여러 통 발송(두 번째 통 일시 실패) → 재시도는 남은 팀만 → 같은 회차 재계획
   은 새 전달 없음 → 권한 회수 받는 사람은 영구 실패
"""

import json
import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(sys.argv[1])
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).parent))

import pg_disposable as pg_harness  # noqa: E402
import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

DB = "execteams"
URL = f"postgresql://postgres@localhost:{pg_harness.PORT}/{DB}"
DAY = date(2026, 12, 22)
results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def apply(path: Path):
    r = pg_harness.psql(DB, "-f", str(path))
    return "" if r.returncode == 0 else (r.stderr or "").strip().splitlines()[-1:]


def files():
    text = (REPO / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    block = text[text.index("FILES=(") : text.index("\n)\n", text.index("FILES=("))]
    return [f for f in re.findall(r"^\s+([\w.-]+\.sql)", block, re.M) if "embedding" not in f]


def old_schema() -> Path:
    """앞 판(이 기능 전) 관점 스키마. git 에서 꺼내 임시 파일로."""
    out = Path(os.environ.get("TEMP", "/tmp")) / "perspective_report_schema.before.sql"
    got = subprocess.run(
        ["git", "-C", str(REPO), "show", "2eb98e5c:deploy/sql/perspective_report_schema.sql"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out.write_text(got.stdout, encoding="utf-8")
    return out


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
    names = files()
    cut = names.index("perspective_report_schema.sql")
    bad = [(n, e) for n in names[:cut] if (e := apply(REPO / "deploy/sql" / n))]
    ok("schemas before perspective apply", not bad, str(bad))
    err = apply(old_schema())
    ok("previous perspective schema applies", not err, str(err))
    with psycopg.connect(URL, row_factory=dict_row) as c:
        c.execute("UPDATE perspective_policy SET enabled = true WHERE perspective = 'ceo'")
        c.execute(
            "INSERT INTO org_report (id, org_code, kind, period_start, report_revision, blocks)"
            " VALUES ('old1', 'view:ceo', 'weekly', '2026-12-07', 'r', '[]')"
        )
        c.execute(
            "INSERT INTO org_report_delivery (report_id, channel, recipient_emp_no, workspace,"
            " slack_user, status) VALUES ('old1', 'vipbot', 'X1', 'exec', 'UX1', 'sent')"
        )
        c.commit()
    bad = [(n, e) for n in names[cut:] if (e := apply(REPO / "deploy/sql" / n))]
    ok("new perspective schema upgrades in place", not bad, str(bad))
    with psycopg.connect(URL, row_factory=dict_row) as c:
        pol = {
            r["perspective"]: (r["enabled"], list(r["kinds"]))
            for r in c.execute("SELECT perspective, enabled, kinds FROM perspective_policy")
        }
        ok(
            "exec_teams row is off by default (daily+weekly)",
            pol.get("exec_teams") == (False, ["daily", "weekly"]),
            str(pol),
        )
        ok("operator's enabled ceo is kept", pol.get("ceo", (None,))[0] is True)
        old = c.execute(
            "SELECT sent_units FROM org_report_delivery WHERE report_id='old1'"
        ).fetchone()
        ok("existing delivery gets empty sent_units", old and old["sent_units"] == [])
        try:
            c.execute(
                "INSERT INTO perspective_recipient (perspective, emp_no, updated_by) VALUES ('bogus','E1','t')"
            )
            ok("unknown perspective recipient rejected", False)
        except psycopg.errors.CheckViolation:
            c.rollback()
            ok("unknown perspective recipient rejected", True)
    seed()
    bad = [(n, e) for n in names if (e := apply(REPO / "deploy/sql" / n))]
    ok("full re-apply with exec_teams rows present is idempotent", not bad, str(bad))
    with psycopg.connect(URL, row_factory=dict_row) as c:
        row = c.execute(
            "SELECT enabled FROM perspective_policy WHERE perspective='exec_teams'"
        ).fetchone()
        ok("re-apply keeps exec_teams enabled", row["enabled"] is True)
    scenarios()
    print(f"\n{sum(1 for _, g, _ in results if g)}/{len(results)} passed")
    return 0 if all(g for _, g, _ in results) else 1


TEAMS = [(f"ABB{400 + i}", f"시험{i:02d}팀") for i in range(14)]


def seed():
    with psycopg.connect(URL, row_factory=dict_row) as c:
        c.execute(
            "INSERT INTO org_unit (code, name, kind, parent_code, active, company_code)"
            " VALUES ('ABB300','토목본부','hq',NULL,true,'TY')"
        )
        for code, name in TEAMS:
            c.execute(
                "INSERT INTO org_unit (code, name, kind, parent_code, active, company_code)"
                " VALUES (%s,%s,'team','ABB300',true,'TY')",
                (code, name),
            )
        for emp in ("EX1", "EX2"):
            c.execute(
                "INSERT INTO employee (emp_no, name, org_code, position, active)"
                " VALUES (%s,'x','ABB300','임원',true)",
                (emp,),
            )
            c.execute(
                "INSERT INTO user_identity (emp_no, workspace, slack_user, verified_by)"
                " VALUES (%s,'exec',%s,'manual')",
                (emp, "U" + emp),
            )
            c.execute(
                "INSERT INTO bot_access (bot, emp_no, reason, granted_by) VALUES ('vipbot',%s,'t','t')",
                (emp,),
            )
            c.execute(
                "INSERT INTO perspective_recipient (perspective, emp_no, updated_by)"
                " VALUES ('exec_teams',%s,'t')",
                (emp,),
            )
        for i in range(len(TEAMS)):
            ch = f"C{i:08d}"
            c.execute(
                "INSERT INTO bot_source_channel (bot, workspace, channel_id, reason, added_by)"
                " VALUES ('vipbot','mgmt',%s,'t','t')",
                (ch,),
            )
            ref = [
                {
                    "kind": "archive_line",
                    "document_path": f"workspaces/mgmt/channels/{ch}/raw/{DAY}.md",
                }
            ]
            sections = {
                key: [{"text": f"{key}{i}-{j} " + "가" * 120, "refs": ref} for j in range(3)]
                for key in ("achievements", "risks")
            }
            c.execute(
                "INSERT INTO channel_day_digest (id, workspace, channel_id, day, revision, body,"
                " source_files, model, provider, prompt_revision, sections)"
                " VALUES (%s,'mgmt',%s,%s,'r','b','[]','m','p','v',%s::jsonb)",
                (f"d-{ch}", ch, DAY, json.dumps(sections, ensure_ascii=False)),
            )
        c.execute(
            "UPDATE perspective_policy SET enabled = true, kinds = ARRAY['daily']"
            " WHERE perspective = 'exec_teams'"
        )
        c.commit()


class Client:
    def __init__(self, fail_at=0):
        self.posts, self.calls, self.fail_at = [], 0, fail_at

    def conversations_open(self, users):
        return {"channel": {"id": "D" + users}}

    def chat_postMessage(self, **kw):
        self.calls += 1
        if self.calls == self.fail_at:
            from slack_sdk.errors import SlackApiError

            raise SlackApiError("ratelimited", {"ok": False, "error": "ratelimited"})
        self.posts.append(kw)


def scenarios():
    from tybot import org_report as rep
    from tybot import perspective_report as pr

    channels = [
        rep.OrgChannel("mgmt", f"C{i:08d}", f"#팀-시험{i:02d}_{code.lower()}-주간보고", code)
        for i, (code, _n) in enumerate(TEAMS)
    ]
    rep.org_channels = lambda conn, root, active: channels  # 아카이브 파일 대신 이름 매핑만 고정
    with psycopg.connect(URL, row_factory=dict_row) as c:
        policy = pr.load_policy(c)
        stats = pr.plan(c, "/a", "daily", DAY, vip_workspaces=["exec"], policy=policy, active=[])
        ok(
            "plan: one report, two deliveries",
            stats.reports == 1 and stats.deliveries == 2,
            str(stats.to_json()),
        )
        c.execute(
            "UPDATE bot_access SET revoked_at = now(), revoked_by='t', revoke_reason='t'"
            " WHERE emp_no='EX2'"
        )
        c.commit()
        client = Client(fail_at=2)
        got = pr.send_due(c, {"exec": client})
        rows = {
            r["recipient_emp_no"]: r
            for r in c.execute(
                "SELECT recipient_emp_no, status, error_code, sent_units FROM org_report_delivery"
                " WHERE channel='vipbot' AND report_id <> 'old1'"
            )
        }
        ok(
            "revoked recipient fails permanently",
            rows["EX2"]["status"] == "failed" and rows["EX2"]["error_code"] == "no_grant",
            str(rows["EX2"]),
        )
        ok(
            "partial failure keeps queued with sent teams recorded",
            rows["EX1"]["status"] == "queued" and len(rows["EX1"]["sent_units"]) >= 1,
            f"{rows['EX1']['status']} {len(rows['EX1']['sent_units'])} {got.to_json()}",
        )
        c.execute(
            "UPDATE org_report_delivery SET next_attempt_at = now() WHERE recipient_emp_no='EX1'"
        )
        c.commit()
        pr.send_due(c, {"exec": client})
        texts = [p["text"] for p in client.posts]
        names = [n for t in texts for n in re.findall(r"^━ \*([^*]+)\*", t, flags=re.M)]
        ok("every team exactly once across all parts", names == [n for _c, n in TEAMS], str(names))
        ok("every part within the Slack limit", all(len(t) <= rep.MESSAGE_MAX_CHARS for t in texts))
        ok(
            "retry parts are marked 이어서",
            all("(이어서 " in t.split("\n", 1)[0] for t in texts[1:]),
        )
        row = c.execute(
            "SELECT status, cardinality(sent_units) AS n FROM org_report_delivery WHERE recipient_emp_no='EX1'"
        ).fetchone()
        ok(
            "delivery ends sent with all teams recorded",
            row["status"] == "sent" and row["n"] == len(TEAMS),
            str(row),
        )
        again = pr.plan(c, "/a", "daily", DAY, vip_workspaces=["exec"], policy=policy, active=[])
        ok("same period re-plan queues nothing", again.deliveries == 0, str(again.to_json()))
        ok("re-plan sends nothing", pr.send_due(c, {"exec": client}).sent == 0)


if __name__ == "__main__":
    raise SystemExit(main())
