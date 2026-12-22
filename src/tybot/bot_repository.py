"""B-114 Git 태그의 선언·프롬프트를 실행 없이 검역한다."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import tomllib
import zipfile
from pathlib import Path

from .bot_profile import BotProfileError

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "tybot-profile"
TEMPLATE_FILES = (
    "AGENTS.md", "CLAUDE.md", "README.md", "bot.toml", "prompts/answer.md",
    "tests/cases.json", "scripts/validate.py", ".github/workflows/check.yml", ".gitignore",
)
TAG = re.compile(r"v([0-9]+\.[0-9]+\.[0-9]+)")
REPO = re.compile(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")


def digest(raw: dict) -> str:
    body = copy.deepcopy(raw)
    body.pop("source", None)
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def validate_source(raw) -> None:
    source = raw.get("source")
    if not isinstance(source, dict) or set(source) != {"repo", "tag", "commit", "sha256"}:
        raise BotProfileError("repository-source-required")
    if not REPO.fullmatch(str(source["repo"])) or not TAG.fullmatch(str(source["tag"])):
        raise BotProfileError("repository-source-invalid")
    if not re.fullmatch(r"[0-9a-f]{40}", str(source["commit"])):
        raise BotProfileError("repository-source-invalid")
    if source["sha256"] != digest(dict(raw)):
        raise BotProfileError("repository-source-hash-mismatch")


def inspect(root: Path, *, key: str, repo: str, tag: str, commit: str) -> dict:
    from . import bot_profile, bot_profile_store
    from .console.bot_executor import check_tree

    check_tree(root)
    match = TAG.fullmatch(tag)
    if not match or not REPO.fullmatch(repo):
        raise BotProfileError("repository-source-invalid")
    manifest_path = root / "bot.toml"
    if manifest_path.stat().st_size > 64000:
        raise BotProfileError("repository-manifest-too-large")
    raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    if raw.pop("version", None) != match[1] or raw.get("key") != key:
        raise BotProfileError("repository-version-or-key-mismatch")
    prompts = raw.get("prompts", {})
    if not isinstance(prompts, dict):
        raise BotProfileError("invalid-type", "prompts")
    if "source" in raw or "answer" in prompts:
        raise BotProfileError("repository-source-invalid")
    if prompts.pop("answer_file", None) != "prompts/answer.md":
        raise BotProfileError("repository-prompt-path")
    prompt = root / "prompts" / "answer.md"
    if prompt.stat().st_size > 16000:
        raise BotProfileError("repository-prompt-too-large")
    prompts["answer"] = prompt.read_text(encoding="utf-8")
    if not prompts["answer"].strip():
        raise BotProfileError("repository-prompt-empty")
    cases_path = root / "tests" / "cases.json"
    if cases_path.stat().st_size > 64000:
        raise BotProfileError("repository-cases-too-large")
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not 1 <= len(cases) <= 100:
        raise BotProfileError("repository-cases-invalid")
    fields = {"id", "question", "evidence", "must_include", "must_not_include"}
    for case in cases:
        if not isinstance(case, dict) or set(case) != fields:
            raise BotProfileError("repository-cases-invalid")
        if not all(isinstance(case[k], str) and case[k].strip() for k in ("id", "question")):
            raise BotProfileError("repository-cases-invalid")
        for field in ("evidence", "must_include", "must_not_include"):
            if not isinstance(case[field], list) or not all(
                isinstance(item, str) for item in case[field]
            ):
                raise BotProfileError("repository-cases-invalid")
    raw.setdefault("delivery", {"private_answers": False, "prefer_canvas": False})
    raw.setdefault("hooks", [])
    raw.setdefault("report_perspective", "none")
    raw.setdefault("summary_engine", "internal")
    from .sensitive_mask import mask_sensitive

    try:
        manifest_text = json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        raise BotProfileError("invalid-value", "manifest") from None
    if mask_sensitive(manifest_text).masked:
        raise BotProfileError("repository-sensitive-content")
    raw["source"] = {"repo": repo, "tag": tag, "commit": commit, "sha256": digest(raw)}
    bot_profile.validate(raw)
    bot_profile_store.check_generic_fit(raw)
    return raw


def template_zip() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(TEMPLATE_FILES):
            path = TEMPLATE / name
            if not path.is_file() or path.is_symlink():
                raise OSError("template-file-missing")
            info = zipfile.ZipInfo("tybot-profile/" + name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    return output.getvalue()
