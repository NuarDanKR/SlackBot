"""B-114 Git 태그의 선언·프롬프트·업무 코드를 실행 없이 검역한다.

업무 코드(`business/`)는 여기서 **실행하지 않는다.** 파일 종류·크기·경로만 보고 해시를
만들고, 빌드에 쓸 불변 묶음(`snapshot`)을 만든다. 실행은 root 빌드 helper 의 네트워크 없는
일회성 컨테이너에서만 한다(`deploy/tybot-business-build`).
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import re
import tarfile
import tomllib
import zipfile
from pathlib import Path

from .bot_profile import BotProfileError

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "tybot-profile"
TEMPLATE_FILES = (
    "AGENTS.md", "CLAUDE.md", "README.md", "bot.toml", "prompts/answer.md",
    "tests/cases.json", "scripts/validate.py", ".github/workflows/check.yml", ".gitignore",
    "business/handler.py", "tests/business_cases.json", "tests/test_handler.py",
    "docs/CONTRACT.md",
)
#: 템플릿에 넣되 정본은 서버 코드인 파일. 개발 PC 와 서버가 같은 계약 코드를 쓴다.
GENERATED_FILES = {"scripts/tybot_runner.py": Path(__file__).with_name("business_runner.py")}
TAG = re.compile(r"v([0-9]+\.[0-9]+\.[0-9]+)")
REPO = re.compile(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")

BUSINESS_DIR = "business"
BUSINESS_CASES = "tests/business_cases.json"
BUSINESS_SUFFIXES = (".py", ".json", ".md", ".txt", ".csv")
#: 외부 패키지 선언. 의존성 설치 단계(해시 고정·wheel 만)를 열기 전에는 거절한다.
BUSINESS_DEPENDENCY_FILES = ("requirements.txt", "pyproject.toml", "setup.py", "setup.cfg")
BUSINESS_NAME = re.compile(r"business/[A-Za-z0-9_][A-Za-z0-9_./-]{0,120}")
SNAPSHOT_NAME = re.compile(
    r"bot\.toml|tests/business_cases\.json|business/[A-Za-z0-9_][A-Za-z0-9_./-]{0,120}"
)
BUSINESS_MAX_FILE = 256 * 1024
BUSINESS_MAX_TOTAL = 1024 * 1024
BUSINESS_MAX_FILES = 200
SNAPSHOT_MAX = 2 * 1024 * 1024


def digest(raw: dict) -> str:
    body = copy.deepcopy(raw)
    body.pop("source", None)
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def business_files(root: Path) -> list[tuple[str, bytes]]:
    """`business/` 의 파일 (상대 경로, 내용). 정렬돼 있어 해시가 재현된다."""
    base = root / BUSINESS_DIR
    if base.is_symlink() or not (base / "handler.py").is_file():
        raise BotProfileError("business-handler-path")
    files: list[tuple[str, bytes]] = []
    total = 0
    for path in sorted(base.rglob("*")):
        if path.is_symlink():
            raise BotProfileError("business-files-invalid")
        if path.is_dir():
            continue
        rel = path.relative_to(root).as_posix()
        if path.name in BUSINESS_DEPENDENCY_FILES:
            raise BotProfileError("business-dependencies-unsupported")
        if not BUSINESS_NAME.fullmatch(rel) or ".." in rel.split("/") \
                or not rel.endswith(BUSINESS_SUFFIXES):
            raise BotProfileError("business-files-invalid")
        data = path.read_bytes()
        total += len(data)
        if len(data) > BUSINESS_MAX_FILE or total > BUSINESS_MAX_TOTAL \
                or len(files) >= BUSINESS_MAX_FILES:
            raise BotProfileError("business-files-invalid")
        files.append((rel, data))
    return files


def business_sha(files: list[tuple[str, bytes]]) -> str:
    body = hashlib.sha256()
    for name, data in files:
        body.update(name.encode("utf-8") + b"\0" + hashlib.sha256(data).hexdigest().encode() + b"\n")
    return body.hexdigest()


def _inspect_business(root: Path, raw: dict) -> None:
    section = raw["business"]
    if not isinstance(section, dict):
        raise BotProfileError("invalid-type", "business")
    if "sha256" in section:
        # 해시는 서버가 검역한 파일로 만든다. 저장소가 적은 값을 믿지 않는다.
        raise BotProfileError("business-source-required")
    section["sha256"] = business_sha(business_files(root))
    cases = root / BUSINESS_CASES
    if not cases.is_file() or cases.stat().st_size > 64000:
        raise BotProfileError("business-cases-invalid")
    from .business_runner import ContractError, check_cases

    try:
        check_cases(json.loads(cases.read_text(encoding="utf-8")))
    except (ContractError, ValueError):
        raise BotProfileError("business-cases-invalid") from None


def snapshot(root: Path) -> bytes:
    """빌드할 불변 묶음(tar.gz). 같은 파일이면 같은 바이트다. 태그를 다시 가져오지 않는다."""
    entries = [
        ("bot.toml", (root / "bot.toml").read_bytes()),
        (BUSINESS_CASES, (root / BUSINESS_CASES).read_bytes()),
        *business_files(root),
    ]
    output = io.BytesIO()
    with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as packed, \
            tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    data = output.getvalue()
    if len(data) > SNAPSHOT_MAX:
        raise BotProfileError("business-files-invalid")
    return data


def extract_snapshot(data: bytes, dest: Path) -> None:
    """묶음을 `dest`(없어야 한다)에 푼다. 일반 파일·허용 경로만 — 링크·경로 탈출은 거절."""
    if len(data) > SNAPSHOT_MAX:
        raise BotProfileError("business-files-invalid")
    dest.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = tar.getmembers()
        if len(members) > BUSINESS_MAX_FILES + 2:
            raise BotProfileError("business-files-invalid")
        for member in members:
            name = member.name
            if not member.isfile() or not SNAPSHOT_NAME.fullmatch(name) \
                    or ".." in name.split("/") or member.size > BUSINESS_MAX_FILE:
                raise BotProfileError("business-files-invalid")
            source = tar.extractfile(member)
            if source is None:
                raise BotProfileError("business-files-invalid")
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read(BUSINESS_MAX_FILE + 1))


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
    if "business" in raw:
        _inspect_business(root, raw)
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
        sources = {name: TEMPLATE / name for name in TEMPLATE_FILES} | GENERATED_FILES
        for name in sorted(sources):
            path = sources[name]
            if not path.is_file() or path.is_symlink():
                raise OSError("template-file-missing")
            info = zipfile.ZipInfo("tybot-profile/" + name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    return output.getvalue()
