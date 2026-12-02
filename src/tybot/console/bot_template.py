"""봇 기본 뼈대 내려받기 — `templates/tybot-bot/` 를 ZIP 으로.

설계: `docs/design/bot-registration.md` §템플릿

## 왜 콘솔에서 내려주나

GitHub 템플릿 저장소를 따로 두면 그 저장소와 서버의 규격(`specialist_wire`·런타임 helper)이
따로 움직인다. 저장소 안의 사본을 내려주면 **지금 서버가 받는 규격 그대로**다 — 규격을
바꾸는 커밋이 템플릿도 같이 고친다(`tests/test_bot_template.py`).

## 등록한 봇이면 채워서 준다

`key` 를 주면 매니페스트의 `key`·`name`·`domain` 을 그 봇 것으로 바꾼다. 실행 형태가
독립 실행이면 루트 매니페스트도 v2로 골라 준다. 개발자가 파일을 복사하다 틀리는 일을
템플릿 생성 단계에서 없앤다.
"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "templates" / "tybot-bot"
PLACEHOLDER_KEY = "example-specialist"
SKIP_PARTS = {"__pycache__", ".git", ".pytest_cache"}
#: 한 묶음 상한. 뼈대가 이것보다 커지면 무엇인가 잘못 들어간 것이다.
MAX_BYTES = 2 * 1024 * 1024

_TOML_STRING = re.compile(r'^(?P<field>key|name|domain)\s*=\s*"[^"\n]*"\s*$', re.M)


class TemplateMissing(RuntimeError):
    """서버에 템플릿 사본이 없다."""


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()


def personalize(text: str, *, key: str, name: str, domain: str) -> str:
    values = {"key": key, "name": name, "domain": domain}

    def swap(match: re.Match) -> str:
        field = match.group("field")
        return f'{field} = "{_toml_escape(values[field])[:80]}"'

    return _TOML_STRING.sub(swap, text)


def build_zip(bot: dict | None = None, *, root: Path = TEMPLATE_DIR) -> tuple[str, bytes]:
    """`(파일 이름, ZIP 바이트)`. 파일 순서·시각을 고정한다 — 같은 입력이면 같은 바이트다."""
    if not root.is_dir():
        raise TemplateMissing("서버에 봇 기본 뼈대가 없습니다(templates/tybot-bot).")
    key = str((bot or {}).get("key") or "")
    folder = f"tybot-bot-{key}" if key else "tybot-bot-template"
    buffer = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if path.is_symlink() or not path.is_file() or SKIP_PARTS & set(rel.parts):
                continue
            data = path.read_bytes()
            if (
                bot
                and str(bot.get("runtime_kind") or "") == "independent"
                and rel.as_posix() == "tybot-specialist.toml"
            ):
                data = (root / "service" / "tybot-specialist.independent.toml").read_bytes()
            if bot and path.name.endswith(".toml") and path.name.startswith("tybot-specialist"):
                data = personalize(
                    data.decode("utf-8"), key=key,
                    name=str(bot.get("name") or key),
                    domain=str(bot.get("domain") or bot.get("name") or key),
                ).encode("utf-8")
            total += len(data)
            if total > MAX_BYTES:
                raise TemplateMissing("봇 기본 뼈대가 너무 큽니다. 템플릿을 확인하세요.")
            info = zipfile.ZipInfo(f"{folder}/{rel.as_posix()}", date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    return f"{folder}.zip", buffer.getvalue()
