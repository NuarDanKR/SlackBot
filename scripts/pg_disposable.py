"""폐기용 PostgreSQL 하니스 — 새 DB 를 만들고 apply-schema.sh 순서로 스키마를 두 번 적용한다.

    python scripts/pg_disposable.py <repo_root> <dbname>

**개발 PC 전용.** `PG_DISPOSABLE_PSQL`(psql 경로), `PG_DISPOSABLE_PORT`(기본 55499 — 서버 운영 DB 포트 55432 와 일부러 다르게) 의
localhost 클러스터만 건드린다. 운영·공유 DB 에 쓰지 마라 — DB 를 DROP 한다.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

PSQL = os.getenv("PG_DISPOSABLE_PSQL", str(Path.home() / "scoop/apps/postgresql/current/bin/psql.exe"))
PORT = os.getenv("PG_DISPOSABLE_PORT", "55499")

# 서버에서는 돌지 않는다. 운영 클러스터의 DB 를 DROP 할 수 있다.
if Path("/opt/tybot").exists() or PORT == "55432":
    raise SystemExit("pg_disposable: 서버(/opt/tybot)나 운영 포트(55432)에서는 실행하지 않는다.")
BASE = ["-h", "localhost", "-p", PORT, "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-q"]


def psql(db, *args, input_sql=None):
    return subprocess.run(
        [PSQL, *BASE, "-d", db, *args],
        input=input_sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PGCLIENTENCODING": "UTF8", "LC_MESSAGES": "C"},
    )


def main():
    repo, db = Path(sys.argv[1]), sys.argv[2]
    psql("postgres", "-c", f"DROP DATABASE IF EXISTS {db}")
    r = psql("postgres", "-c", f"CREATE DATABASE {db}")
    assert r.returncode == 0, r.stderr
    roles = ["tyslackai", "tybot_vision", "tybot_vipbot", "tybot_vipbot_definer", "tybot"]
    for role in roles:
        psql(
            db,
            "-c",
            f"DO $$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{role}') "
            f"THEN CREATE ROLE {role} NOLOGIN; END IF; END$$",
        )
    text = (repo / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    block = text[text.index("FILES=(") : text.index("\n)\n", text.index("FILES=("))]
    files = re.findall(r"^\s+([\w.-]+\.sql)", block, re.M)
    for round_no in (1, 2):
        bad = []
        for name in files:
            r = psql(db, "-f", str(repo / "deploy/sql" / name))
            if r.returncode != 0:
                bad.append((name, r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "?"))
        print(f"round {round_no}: {len(files)} files, {len(bad)} failed")
        for name, err in bad:
            print(f"  FAIL {name}: {err[:200]}")


if __name__ == "__main__":
    main()
