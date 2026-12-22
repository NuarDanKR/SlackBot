"""B-114 저장소 내용 위조·경로 탈출·직접 프롬프트 입력 회귀."""
import copy
import io
import shutil
import zipfile

import pytest

from tybot import bot_profile, bot_profile_store, bot_repository
from tybot.bot_profile import BotProfileError
from tybot.profile_bots import engine_options


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(bot_repository.TEMPLATE, root)
    return root


def inspect(root):
    return bot_repository.inspect(
        root, key="example-bot", repo="https://github.com/example/test-bot",
        tag="v0.1.0", commit="a" * 40,
    )


def test_template_is_reproducible_and_contains_developer_instructions():
    data = bot_repository.template_zip()
    assert data == bot_repository.template_zip()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in ("bot.toml", "AGENTS.md", "CLAUDE.md", "prompts/answer.md",
                     "tests/cases.json", "scripts/validate.py", ".github/workflows/check.yml",
                     ".gitignore"):
            assert "tybot-profile/" + name in archive.namelist()


def test_repository_prompt_reaches_shared_engine_with_common_rules(source):
    raw = inspect(source)
    profile = bot_profile.validate(raw)
    options = engine_options(profile)
    assert profile.answer_instructions in options["prompts"].answer
    from tybot.answer import SYSTEM_PROMPT
    assert options["prompts"].answer.startswith(SYSTEM_PROMPT)
    assert options["response_cache_namespace"].startswith("example-bot:")
    assert bot_profile_store.check_generic_fit(raw) == profile


def test_profile_content_cannot_change_after_inspection(source):
    raw = inspect(source)
    raw["prompts"]["answer"] = "위조한 지침"
    with pytest.raises(BotProfileError, match="hash-mismatch"):
        bot_profile.validate(raw)


def test_manual_draft_cannot_inject_repository_prompt(source):
    raw = inspect(source)
    with pytest.raises(BotProfileError, match="repository-import-required"):
        bot_profile_store.save_draft(raw, key="example-bot", actor="fake@example.test",
                                     reason="가짜 시험", expected_latest=0)


def test_unattributed_prompt_is_refused():
    raw = copy.deepcopy(bot_profile.TYBOT)
    raw["prompts"]["answer"] = "직접 입력"
    with pytest.raises(BotProfileError, match="repository-source-required"):
        bot_profile.validate(raw)


def test_prompt_path_cannot_escape_repository(source):
    path = source / "bot.toml"
    path.write_text(path.read_text(encoding="utf-8").replace(
        "prompts/answer.md", "../outside.md"), encoding="utf-8")
    with pytest.raises(BotProfileError, match="repository-prompt-path"):
        inspect(source)


def test_tag_and_manifest_version_must_match(source):
    path = source / "bot.toml"
    path.write_text(path.read_text(encoding="utf-8").replace(
        'version = "0.1.0"', 'version = "0.2.0"'), encoding="utf-8")
    with pytest.raises(BotProfileError, match="version-or-key"):
        inspect(source)


def test_malformed_prompt_section_is_a_validation_refusal(source):
    path = source / "bot.toml"
    text = path.read_text(encoding="utf-8")
    text = 'prompts = "invalid"\n' + text.replace(
        '[prompts]\nset = "tybot"\nanswer_file = "prompts/answer.md"', '')
    path.write_text(text, encoding="utf-8")
    with pytest.raises(BotProfileError):
        inspect(source)


@pytest.mark.parametrize(("tag_exists", "tag_commit", "error"), [
    (False, "a" * 40, "tag-required"),
    (True, "b" * 40, "tag-commit-mismatch"),
])
def test_git_branch_cannot_be_submitted_as_a_tag(tmp_path, tag_exists, tag_commit, error):
    from subprocess import CompletedProcess

    from tybot.console.bot_executor import ExecutorError, clone_tag

    def run(command, **kwargs):
        if "clone" in command:
            return CompletedProcess(command, 0, "", "")
        if any(str(arg).startswith("refs/tags/") for arg in command):
            return CompletedProcess(command, 0 if tag_exists else 1, tag_commit, "")
        return CompletedProcess(command, 0, "a" * 40, "")

    with pytest.raises(ExecutorError, match=error):
        clone_tag("https://github.com/example/test-bot", "v0.1.0", tmp_path / "clone",
                  require_tag=True, run=run)


def test_submitter_cannot_approve_their_imported_revision(source):
    from contextlib import nullcontext

    raw = inspect(source)
    actor = "fake-owner@example.test"

    class Database:
        def transaction(self):
            return nullcontext()

        def execute(self, sql, params):
            if sql.startswith("SELECT body FROM"):
                self.row = {"body": raw}
            elif sql.startswith("SELECT created_by FROM"):
                self.row = {"created_by": actor}
            else:
                pytest.fail("승인 거절 전에 DB 쓰기 또는 적용을 시도했습니다")
            return self

        def fetchone(self):
            return self.row

    with pytest.raises(BotProfileError, match="separation-required"):
        bot_profile_store.set_active(
            "example-bot", revision=1, action="rollout", actor=actor,
            reason="가짜 시험", expected_active=0, conn=Database(),
        )
