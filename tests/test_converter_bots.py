"""HWP 변환을 변환 앱(rhwp)에 넘기는 경계 (2026-11-09 오너 결정).

원칙 1 의 예외라서 **좁게** 받는지를 건다 — 지정된 앱 ID 만, PDF 파일만, 글은
버리고. 그리고 앱이 지정되지 않으면 아무것도 바뀌지 않는지를 건다.
"""
from __future__ import annotations

import pytest

from tybot import attachment_review, conversion_policy, question_files
from tybot.archive import backfill, converter_bots, files
from tybot.archive import convert as convert_module
from tybot.console import env_settings

APP = "A0CONVERTER1"
OTHER = "A0SOMEOTHER9"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """운영 설정 파일과 캐시가 시험 사이로 새지 않게 막는다."""
    monkeypatch.setenv("ENV_SETTINGS_PATH", str(tmp_path / "managed.env"))
    monkeypatch.setattr(converter_bots, "PRODUCTION_MANAGED_ENV", tmp_path / "absent.env")
    monkeypatch.delenv(converter_bots.CONVERTER_APPS_ENV, raising=False)
    converter_bots.clear_cache()
    yield
    converter_bots.clear_cache()


def _enable(monkeypatch, value: str = APP) -> None:
    """DB 정본에 앱 ID 를 둔 것과 같다. 정본은 이제 DB 다(B-89 후속)."""
    conversion_policy.set_override(conversion_policy.from_db([value]))


def _app_message(**over) -> dict:
    message = {
        "ts": "1790000000.000100",
        "user": "U0RHWPBOT",
        "bot_id": "B0RHWP",
        "app_id": APP,
        "subtype": "bot_message",
        "text": "변환했습니다 — 이 안내문은 봇 출력이다",
        "files": [
            {"id": "F1", "name": "주간보고.pdf", "filetype": "pdf"},
            {"id": "F2", "name": "주간보고.hwp", "filetype": "hwp"},
        ],
    }
    message.update(over)
    return message


# --- 앱 ID 목록 --------------------------------------------------------------


def test_nothing_is_delegated_until_an_app_is_named():
    assert converter_bots.converter_app_ids() == frozenset()
    assert converter_bots.conversion_delegated() is False
    assert converter_bots.converted_document_message(_app_message()) is None


def test_malformed_db_ids_are_unknown_not_widened():
    # 틀린 값이 「아무 앱이나」 로 넓어지면 원칙 1 의 예외가 열린다. 고쳐 읽지도 않는다 —
    # 정본이 틀리면 모른다고 하고, 모르면 아무 앱의 PDF 도 받지 않는다.
    policy = conversion_policy.policy_from_row({
        "rhwp_app_ids": [APP.lower(), "bot-name", "*"],
        "recheck_limit": 50, "rhwp_grace_hours": 6, "revision": 3,
    })
    conversion_policy.set_override(policy)
    assert converter_bots.converter_app_ids() == frozenset()
    assert converter_bots.delegation_state() == "unknown"
    assert converter_bots.converted_document_message(_app_message()) is None


def test_console_input_is_validated_as_a_whole():
    assert converter_bots.parse_app_ids(f"{APP}, {APP.lower()}, {OTHER}") == [APP, OTHER]
    with pytest.raises(ValueError):
        converter_bots.parse_app_ids(f"{APP}, rhwp")


# --- 받는 메시지 -------------------------------------------------------------


def test_only_the_pdf_survives_and_the_bot_text_is_dropped(monkeypatch):
    _enable(monkeypatch)
    kept = converter_bots.converted_document_message(_app_message())
    assert kept is not None
    assert kept["text"] == ""
    assert [item["name"] for item in kept["files"]] == ["주간보고.pdf"]
    assert "bot_id" not in kept and "app_id" not in kept
    # 사람이 올린 파일로 확인됐다고 적히지 않게 하는 표식.
    assert kept[converter_bots.CONVERTER_MARK] == APP


def test_app_id_from_bot_profile_is_recognised(monkeypatch):
    _enable(monkeypatch)
    message = _app_message(app_id=None, bot_profile={"app_id": APP})
    assert converter_bots.converted_document_message(message) is not None


@pytest.mark.parametrize(
    "over",
    [
        {"app_id": OTHER},  # 지정되지 않은 앱
        {"files": [{"id": "F2", "name": "주간보고.hwp", "filetype": "hwp"}]},  # PDF 없음
        {"subtype": "message_changed"},  # 수정 이벤트는 revision 경로다
        {"ts": ""},
        {"user": "", "bot_id": ""},
    ],
)
def test_everything_else_from_bots_is_still_refused(monkeypatch, over):
    _enable(monkeypatch)
    assert converter_bots.converted_document_message(_app_message(**over)) is None


def test_backfill_keeps_humans_and_strips_the_converter_message(monkeypatch):
    _enable(monkeypatch)
    human = {"ts": "1790000000.000200", "user": "U0PERSON", "text": "확인 부탁드립니다"}
    assert backfill._collectable(human) is human
    assert backfill._collectable(_app_message(app_id=OTHER)) is None
    kept = backfill._collectable(_app_message())
    assert kept is not None and kept["text"] == ""


# --- TYBot 은 HWP 를 직접 변환하지 않는다 -------------------------------------


def test_hwp_conversion_is_never_switched_on(monkeypatch):
    """오너 결정(2026-12-14, B-113): 위임 앱이 없어도 HWP/HWPX 는 직접 변환하지 않는다."""
    assert convert_module.can_convert("hwp") is False
    assert convert_module.can_convert("hwpx") is False
    _enable(monkeypatch)
    assert convert_module.can_convert("hwp") is False
    assert convert_module.can_convert("HWPX") is False
    assert convert_module.can_convert("pdf") is True


@pytest.mark.parametrize("reason", ["db_unavailable", "row_missing", "invalid_value"])
def test_unknown_policy_is_not_read_as_delegation_off(reason):
    """DB 장애·행 없음·잘못된 값을 「꺼짐」 으로 읽으면 TYBot 이 HWP 를 직접 변환한다."""
    conversion_policy.set_override(conversion_policy.unknown(reason))
    assert converter_bots.conversion_delegated() is False  # 「확실히 켜짐」 도 아니다
    assert converter_bots.delegation_state() == "unknown"
    assert convert_module.can_convert("hwp") is False
    assert convert_module.can_convert("hwpx") is False
    assert convert_module.can_convert("pdf") is True
    # 격리 워커는 정책을 모른다 — 형식 처리기만 본다.
    assert convert_module.has_handler("hwp") is True


def test_convert_itself_refuses_hwp_while_the_policy_is_unknown():
    """큐 재처리는 `can_convert` 를 안 거치고 `convert` 를 부른다. 입구에서 막는다."""
    from tybot.archive.external_convert import failure_details

    conversion_policy.set_override(conversion_policy.unknown("db_unavailable"))
    with pytest.raises(convert_module.ConvertError) as caught:
        convert_module.convert("hwp", b"HWP bytes")
    assert failure_details(caught.value) == (converter_bots.POLICY_UNKNOWN_CODE, False)

    conversion_policy.set_override(conversion_policy.from_db([APP]))
    with pytest.raises(convert_module.ConvertError) as caught:
        convert_module.convert("hwpx", b"HWPX bytes")
    assert failure_details(caught.value) == (converter_bots.DELEGATED_CODE, False)


def test_policy_unknown_hold_is_held_in_the_queue():
    from tybot import conversion_queue as queue

    assert queue.next_state(converter_bots.POLICY_UNKNOWN_CODE, False, 1) == queue.HELD


def test_staged_hwp_is_held_not_converted_while_the_policy_is_unknown(monkeypatch, tmp_path):
    conversion_policy.set_override(conversion_policy.unknown("row_missing"))

    def must_not_download(*args, **kwargs):
        raise AssertionError("HWP must not be downloaded (B-113)")

    monkeypatch.setattr(files, "download_bytes", must_not_download)

    def must_not_convert(*args):
        raise AssertionError("HWP must not be converted while delegation is unknown")

    monkeypatch.setattr(files, "convert", must_not_convert)
    storage = files.attachment_storage(tmp_path / "archive", "tyit", "C0TEST")
    (item,) = files.stage_attachments(
        [{"id": "F9", "name": "주간보고.hwp", "filetype": "binary", "size": 18}],
        "test-token", storage,
    )
    assert item.extracted is False
    assert any(line.startswith("[첨부:변환보류]") for line in item.lines)
    (attachment,) = attachment_review.scan(tmp_path / "archive")
    # 원본도 받지 않는다(B-113) — 연결용 메타데이터만 남는다.
    assert attachment.object_path is None
    assert item.collection_excluded is True


def test_staged_hwp_is_kept_as_an_original_and_marked_delegated(monkeypatch, tmp_path):
    _enable(monkeypatch)

    def must_not_download(*args, **kwargs):
        raise AssertionError("HWP must not be downloaded (B-113)")

    monkeypatch.setattr(files, "download_bytes", must_not_download)

    def must_not_convert(*args):
        raise AssertionError("delegated HWP must not reach the converter")

    monkeypatch.setattr(files, "convert", must_not_convert)
    storage = files.attachment_storage(tmp_path / "archive", "tyit", "C0TEST")
    (item,) = files.stage_attachments(
        [{"id": "F9", "name": "주간보고.hwp", "filetype": "binary", "size": 18}],
        "test-token", storage,
    )
    assert item.extracted is False
    assert any(line.startswith("[첨부:변환앱위임]") for line in item.lines)

    (attachment,) = attachment_review.scan(tmp_path / "archive")
    assert attachment.delegated is True
    assert attachment.conversion_failed is False
    assert attachment_review.status_label(attachment) == attachment_review.DELEGATED_LABEL
    assert attachment.object_path is None  # 원본을 받지 않는다(B-113)


def test_hwp_is_linked_without_any_download_attempt(tmp_path, monkeypatch):
    """HWP 는 내려받지 않는다(B-113) — 토큰이 없어도 「처리실패」 가 아니라 위임 참조 줄이다."""
    _enable(monkeypatch)
    storage = files.attachment_storage(tmp_path / "archive", "tyit", "C0TEST")
    (item,) = files.stage_attachments(
        [{"id": "F9", "name": "주간보고.hwp", "filetype": "hwp", "size": 18}],
        None, storage,  # 토큰 없음 — 내려받을 일이 없다
    )
    assert any(line.startswith("[첨부:변환앱위임]") for line in item.lines)
    assert item.collection_excluded is True


def test_question_hwp_asks_for_the_converted_pdf(monkeypatch):
    _enable(monkeypatch)

    def loader(*args):
        raise AssertionError("delegated HWP must not be downloaded for a question")

    got = question_files.read_question_files(
        [{
            "id": "F01234561",
            "name": "주간보고.hwp",
            "filetype": "hwp",
            "size": 1024,
            "url_private_download": "https://files.slack.com/files-pri/T1-F1/a.hwp",
            "permalink": "https://tyit.slack.com/files/U1/F01234561",
        }],
        "xoxb-fixture",
        loader=loader,
    )
    assert got.codes == (question_files.HWP_USE_PDF_CODE,)
    assert "PDF" in question_files.refusal_message(question_files.HWP_USE_PDF_CODE)


# --- 콘솔 설정 ---------------------------------------------------------------


def test_env_settings_no_longer_edit_the_app_list_but_keep_the_legacy_value(monkeypatch):
    """정본은 DB 변환 정책이다. 환경 설정 저장이 전환 기간 fallback 을 지우면 안 된다."""
    base = {"realtimeIngest": True, "autojoinChannels": True, "replyInThread": True}
    monkeypatch.setenv(converter_bots.CONVERTER_APPS_ENV, APP)
    assert env_settings._validate(base)[converter_bots.CONVERTER_APPS_ENV] == APP
    with pytest.raises(ValueError, match="변환 정책"):
        env_settings._validate({**base, "converterAppIds": [OTHER]})
    with pytest.raises(ValueError, match="변환 정책"):
        env_settings._validate({**base, "converterAppIds": []})
    assert "TYBOT_CONVERTER_APP_IDS" not in env_settings.MANAGED_STATIC_KEYS
    assert env_settings.snapshot()["converterPolicyMoved"] is True
