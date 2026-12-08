"""봇 관리 화면의 **말과 경계** — 네 가지를 고정한다.

결정: 2026-09-29 오너 지시.

1. `전문 봇 관리` 메뉴는 없앤다. 두 메뉴를 같이 보이면 어느 쪽이 정본인지 모른다
2. `/manage/specialists` 는 `/manage/bots` 로 보내되 **URL 의 선택은 지킨다**
3. 수집 모드는 **뜻을 먼저** 보인다. `off`·`shadow` 같은 내부 키를 주 화면에
   나란히 붙이면 결국 사람이 키를 읽고 뜻은 장식이 된다
4. 내부 키는 상세·툴팁에서 **확인할 수 있어야** 한다. 로그·감사와 대조할 때 필요하다

프런트엔드 시험 도구가 없으므로 소스를 읽어 고정한다(`test_pf_isolation` 과 같은
방법). 「문서에 적었다」 는 리팩터링을 견디지 못한다.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from console_web_path import console_src_or_skip

ROOT = Path(__file__).resolve().parents[1]
# console-web 은 별도 저장소다. 못 찾으면 모듈 전체를 skip(배포 게이트에서는 실패).
WEB = console_src_or_skip()
MODES = WEB / "botModes.ts"
APP = WEB / "App.tsx"

#: 주 화면에 **맨 값으로** 나오면 안 되는 내부 키.
INTERNAL_KEYS = ("off", "shadow", "active", "paused", "draft", "disabled", "retired")


@pytest.fixture(scope="module")
def modes() -> str:
    return MODES.read_text(encoding="utf-8")


def _table(source: str, name: str) -> dict[str, dict[str, str]]:
    """`export const NAME: Record<...> = { ... }` 안의 항목별 `label`·`key`."""
    start = source.find(f"export const {name}")
    if start < 0:
        return {}
    body = source[start:source.index("\n}\n", start)]
    out: dict[str, dict[str, str]] = {}
    for entry in re.finditer(
        r"^  (\w+): \{(.*?)^  \},", body + "\n  },", re.S | re.M,
    ):
        fields = {}
        for field in ("label", "detail", "key", "tone"):
            found = re.search(rf"{field}:\s*(?:'([^']*)'|\"([^\"]*)\")", entry.group(2))
            if found:
                fields[field] = found.group(1) or found.group(2) or ""
        out[entry.group(1)] = fields
    return out


# --- 3. 뜻을 먼저 -------------------------------------------------------------

def test_every_channel_mode_says_what_changes(modes):
    """`off` 를 본 사람은 「수집이 꺼졌다」 로 읽지만, 원문은 계속 쌓인다."""
    table = _table(modes, "CHANNEL_MODES")

    assert set(table) == {"off", "shadow", "active", "paused"}
    assert table["off"]["label"] == "Archiver 미적용 · Master 유지"
    # 과거값(B-99 2단계). 고를 수 없고, 옛 행을 보여 줄 때만 쓴다.
    assert table["shadow"]["label"] == "과거 그림자(수집 안 함)"
    assert table["active"]["label"] == "Archiver 운영 수집"
    assert table["paused"]["label"] == "일시 중지 · 양쪽 쓰기 중단"


@pytest.mark.parametrize("name", ["CHANNEL_MODES", "CONNECTION_STATES", "ROUTE_MODES"])
def test_no_label_is_a_bare_internal_key(modes, name):
    """키를 주 화면에 나란히 붙이면 사람이 키를 읽고 뜻은 장식이 된다."""
    for state, fields in _table(modes, name).items():
        label = fields.get("label", "")
        assert label, f"{name}.{state} 에 label 이 없다"
        assert label != state
        assert not any(
            re.search(rf"(^|[\s(]){key}([\s)]|$)", label) for key in INTERNAL_KEYS
        ), f"{name}.{state} 의 label 에 내부 키가 그대로 있다: {label}"


@pytest.mark.parametrize("name", ["CHANNEL_MODES", "CONNECTION_STATES", "ROUTE_MODES"])
def test_every_state_explains_the_consequence(modes, name):
    """상태 이름만으로는 무엇이 달라지는지 알 수 없다."""
    for state, fields in _table(modes, name).items():
        assert len(fields.get("detail", "")) >= 15, f"{name}.{state} 의 설명이 너무 짧다"


# --- 4. 키는 상세에서 ---------------------------------------------------------

def test_the_internal_key_is_available_for_the_tooltip(modes):
    """로그·감사에는 키가 찍힌다. 화면에서 확인할 길이 없으면 대조가 안 된다."""
    for name in ("CHANNEL_MODES", "CONNECTION_STATES", "ROUTE_MODES"):
        for state, fields in _table(modes, name).items():
            assert fields.get("key") == state, f"{name}.{state} 의 key 가 다르다"

    assert "내부 값:" in modes, "툴팁이 키를 보여 주는 자리가 없다"
    assert "export function tooltipOf" in modes


def test_an_unknown_value_is_not_silently_blank(modes):
    """조용히 빈칸이 되면 상태가 **없는 것처럼** 보인다."""
    assert "알 수 없는 상태" in modes
    assert "export function meaningOf" in modes


# --- 1·2. 메뉴와 리다이렉트 ----------------------------------------------------

@pytest.fixture(scope="module")
def app_source() -> str:
    return APP.read_text(encoding="utf-8")


def _nav_paths(source: str) -> list[str]:
    block = source[source.index("const NAV"):source.index("const ALL_PATHS")]
    return re.findall(r"path: '([^']+)', label:", block)


def test_the_old_menu_item_is_gone(app_source):
    """두 메뉴가 같이 보이면 어느 쪽이 정본인지 모른다. 그때 사람은 둘 다 연다."""
    paths = _nav_paths(app_source)

    assert "/manage/bots" in paths
    assert "/manage/specialists" not in paths
    assert "전문 봇 관리" not in app_source


def test_the_new_menu_keeps_the_same_permission(app_source):
    """이름만 바꾼다. 권한이 넓어지면 개편이 **권한 변경**이 된다."""
    block = app_source[app_source.index("const NAV"):app_source.index("const ALL_PATHS")]
    (entry,) = re.findall(r"\{ path: '/manage/bots'[^}]*\}", block)

    assert "minimum: 'developer'" in entry
    assert "capability: 'specialists'" in entry


def test_the_old_url_still_lands_somewhere(app_source):
    """옛 북마크가 「없는 화면」 으로 떨어지면 사람은 콘솔이 고장난 줄 안다."""
    assert "'/manage/specialists'" in app_source
    alias = app_source[app_source.index("const path = location.path"):]
    alias = alias[:alias.index("const [authTick")]

    assert "/manage/specialists" in alias and "'/manage/bots'" in alias


def test_the_old_url_is_a_known_path(app_source):
    """모르는 경로면 별칭이 걸리기 전에 404 화면이 먼저 뜬다."""
    registry = app_source[app_source.index("const ALL_PATHS"):]
    registry = registry[:registry.index("\n")]

    assert "'/manage/specialists'" in registry


def test_the_redirect_does_not_touch_the_query(app_source):
    """선택한 봇·워크스페이스는 URL 에 있다. 경로만 바꾸고 쿼리는 그대로 넘긴다."""
    render = app_source[app_source.index("path.startsWith('/manage/bots')"):]
    render = render[:render.index("      )}")]

    assert "query={location.query}" in render
    alias = app_source[app_source.index("const path = location.path"):]
    alias = alias[:alias.index("const [authTick")]
    # 주석은 뺀다. 「쿼리는 그대로 간다」 고 적어 둔 설명이 코드로 세어지면 안 된다.
    code = " ".join(
        line for line in alias.splitlines() if not line.strip().startswith("//")
    )

    assert "location.query" not in code, "별칭이 쿼리를 건드리면 선택이 사라진다"


def test_the_runtime_screen_is_reused_not_rebuilt(app_source):
    """소스·승인·health 기능을 다시 만들지 않는다(§12.1)."""
    assert "runtime={<SpecialistManagement" in app_source


# --- 화면이 런타임을 단정하지 않는다 -------------------------------------------
#
# 2026-09-29 오너 지시 3번. 저장은 기록이고 적용이 아니다. 성공처럼 보이는 표시를
# 하면 연결을 끈 사람은 수집이 멈춘 줄 알고 자리를 뜬다.

BOTS = WEB / "pages" / "Bots.tsx"

#: 화면이 쓰면 안 되는 말. 「지금 그렇게 돌고 있다」 로 읽힌다.
FORBIDDEN_CLAIMS = (
    "적용되었습니다", "적용됐습니다", "반영되었습니다", "반영됐습니다",
    "수집이 시작됩니다", "수집이 시작되었습니다", "수집을 시작합니다",
    "연결되었습니다", "활성화되었습니다", "이제 동작합니다",
)


@pytest.fixture(scope="module")
def bots_page() -> str:
    return BOTS.read_text(encoding="utf-8")


def test_the_page_shows_the_runtime_notice(bots_page):
    """버튼 옆에 작게 적으면 사람은 버튼만 본다. 화면 위쪽에 둔다."""
    assert "export function RuntimeNotice" in bots_page
    assert bots_page.count("<RuntimeNotice effect=") >= 2, "목록·연결 양쪽에 있어야 한다"
    assert "appliesNow" in bots_page


def test_no_screen_text_claims_the_runtime_changed(bots_page):
    for claim in FORBIDDEN_CLAIMS:
        assert claim not in bots_page, f"런타임 동작을 단정한다: {claim}"


def test_saving_distinguishes_connection_from_collection(bots_page):
    """연결 확인 성공을 collector 기동 성공으로 말하지 않는다."""
    assert "토큰 등록과 Slack 연결 확인을 마쳤습니다" in bots_page
    assert "수집은 Archiver 실행 후 시작됩니다" in bots_page
    assert "돌고 있는 프로세스는 그대로입니다" in bots_page


def test_the_token_inputs_are_passwords_and_cleared(bots_page):
    """저장 뒤 화면에 평문이 남아 있을 이유가 없다."""
    assert bots_page.count('type="password"') >= 2
    # 저장 성공 뒤 입력 상태를 통째로 비운다. 2026-12-02 연결 카드를 공용 부품
    # (`BotConnectionCard`)으로 떼면서 모양이 `setDraft(null)` 로 바뀌었다 — 배포 사이에
    # 운영 중인 옛 화면 소스로도 이 시험이 돌므로 둘 다 받는다.
    assert (
        "setDraft({ bot: '', botToken: '', appToken: '', reason: '' })" in bots_page
        or "setDraft(null)" in bots_page
    )
    # 실패해도 평문은 지운다(서버가 저장한 뒤 Slack 확인만 실패할 수 있다).
    assert "? { ...current, botToken: '', appToken: '' }" in bots_page


def test_the_page_never_renders_a_plaintext_token_field(bots_page):
    """서버는 mask 만 준다. 화면이 평문 칸을 읽으려 하면 계약이 어긋난 것이다."""
    for field in ("botToken}", "appToken}", ".botToken ", ".appToken "):
        assert f"slack?.{field}" not in bots_page
    assert "botTokenMask" in bots_page and "appTokenMask" in bots_page


def test_internal_calls_have_no_token_input(bots_page):
    """내부 호출에는 Slack 토큰이 없다. 입력란을 두면 없는 것을 넣으라고 말하는 셈이다."""
    # 설명 문구에도 같은 말이 나오므로 **마크업 자리**를 집는다.
    marker = '<span className="bots-binding-kind">Master 내부 호출</span>'
    internal = bots_page[bots_page.index(marker):]
    internal = internal[:internal.index("</article>")]

    assert "type=\"password\"" not in internal
    assert "내부 호출에는 Slack 토큰이 없습니다" in internal


def test_the_mode_words_come_from_one_place(bots_page):
    """화면마다 문구를 새로 쓰면 같은 상태가 다르게 불린다."""
    assert "from '../botModes'" in bots_page
    assert "meaningOf" in bots_page and "tooltipOf" in bots_page
    # 주 화면 칩에는 뜻만, 키는 title(툴팁)에만.
    assert "title={tooltipOf(meaning)}" in bots_page


def test_the_bot_tabs_are_registered_paths():
    """새로고침에서 404 가 뜨면 사람은 콘솔이 고장난 줄 안다."""
    app = APP.read_text(encoding="utf-8")

    for path in ("/manage/bots/connections", "/manage/bots/runtime"):
        assert path in app
    assert "BOT_TABS" in app


def test_the_tabs_do_not_widen_permission():
    """탭을 메뉴에 넣지 않으므로 권한은 부모 항목이 정한다."""
    app = APP.read_text(encoding="utf-8")

    assert "const permissionPath = path.startsWith('/manage/bots')" in app
    assert "allowed.has(permissionPath)" in app


# --- 기존 화면 회귀 -------------------------------------------------------------

def test_the_license_menu_is_untouched():
    """PR #1 의 메뉴는 이 작업과 무관하게 그대로여야 한다."""
    app = APP.read_text(encoding="utf-8")

    assert "{ path: '/manage/licenses', label: '라이선스 현황', minimum: 'admin' }" in app
    assert "{path === '/manage/licenses' && <Licenses onToast={toast} />}" in app


def test_the_old_specialist_bookmark_still_lands_on_the_bot_page():
    """옛 북마크는 새 화면으로 간다. 선택 쿼리는 그대로 남는다."""
    app = APP.read_text(encoding="utf-8")
    alias = app[app.index("const path = location.path"):]
    alias = alias[:alias.index("const [authTick")]

    assert "'/manage/specialists'" in alias and "'/manage/bots'" in alias
    assert "path.startsWith('/manage/bots')" in app, "그 경로를 그리는 자리가 있어야 한다"


# --- 라우팅 · Manifest · 변경 이력 탭 -------------------------------------------

ROUTING = WEB / "pages" / "BotsRouting.tsx"


@pytest.fixture(scope="module")
def routing_page() -> str:
    return ROUTING.read_text(encoding="utf-8")


def test_the_routing_screen_does_not_claim_a_switch(routing_page):
    """Master 는 아직 배정 표만 보고 라우팅한다. 「전환했다」 로 말하면 거짓이다."""
    for claim in FORBIDDEN_CLAIMS:
        assert claim not in routing_page, claim
    assert "지금 답변 경로는 바뀌지 않습니다" in routing_page
    assert "<RuntimeNotice effect=" in routing_page


def test_route_buttons_use_the_shared_words(routing_page):
    """버튼에 `active` 라고 적으면 무엇이 달라지는지 말하지 않는 셈이다."""
    assert "from '../botModes'" in routing_page
    assert "meaningOf(ROUTE_MODES, mode).label" in routing_page
    assert "title={tooltipOf(meaningOf(ROUTE_MODES, mode))}" in routing_page


def test_the_routing_screen_requires_a_reason(routing_page):
    """사유가 없으면 사고가 났을 때 범위를 정할 수 없다."""
    assert "if (!reason.trim())" in routing_page


def test_the_manifest_screen_separates_identity_from_manifest(routing_page):
    """`auth.test` 성공만으로 Manifest 일치를 표시하지 않는다(§6.2)."""
    assert "토큰 등록 시 자동 연결 확인과는 다른 검사입니다" in routing_page
    assert "스코프가" in routing_page
    assert "Slack 앱 설정이 바뀌지는 않습니다" in routing_page


def test_the_manifest_screen_says_what_is_missing(routing_page):
    """없는 것을 빈칸으로 두면 「대조했는데 비었다」 와 구분되지 않는다."""
    assert "파일 없음" in routing_page
    assert "아직 대조 대상이 아님" in routing_page


def test_the_audit_screen_shows_who_and_why(routing_page):
    assert "바꾼 사람" in routing_page and "사유" in routing_page


def test_all_bot_tabs_are_registered():
    app = APP.read_text(encoding="utf-8")

    for path in (
        "/manage/bots/connections", "/manage/bots/routing",
        "/manage/bots/manifests", "/manage/bots/audit", "/manage/bots/runtime",
    ):
        assert path in app
    assert "BOT_TAB_OF" in app


def test_the_tabs_keep_the_chosen_workspace(bots_page):
    """탭을 옮길 때마다 고른 워크스페이스가 사라지면 매번 다시 고르게 된다."""
    for tab in ("routing", "manifests", "audit"):
        assert f"#/manage/bots/{tab}${{workspace ? `?workspace=${{workspace}}` : ''}}" in bots_page


# --- 워크스페이스 화면에서 토큰 칸을 뺀다 ---------------------------------------
#
# 워크스페이스 하나에 Master·Archiver·Hermes 가 각각 붙는다. 칸 두 개를 두면
# **어느 봇 토큰인지 알 수 없다** — 그 모호함이 지금까지 「Hermes 가 둘」 이었다.

WORKSPACES = WEB / "pages" / "Workspaces.tsx"


@pytest.fixture(scope="module")
def workspaces_page() -> str:
    return WORKSPACES.read_text(encoding="utf-8")


def test_the_workspace_form_has_no_token_input(workspaces_page):
    form = workspaces_page[workspaces_page.index("새 워크스페이스 등록"):]
    form = form[:form.index("크로스 워크스페이스 열람 대상")]

    assert 'id="ws-bot"' not in form
    assert 'id="ws-app"' not in form
    assert 'type="password"' not in form


def test_the_workspace_draft_carries_no_token(workspaces_page):
    """화면이 평문을 들고 있으면, 그 화면에서 도는 어떤 스크립트든 읽을 수 있다."""
    assert "botToken:" not in workspaces_page
    assert "appToken:" not in workspaces_page
    assert "body.botToken" not in workspaces_page


def test_the_workspace_screen_points_at_bot_management(workspaces_page):
    """칸을 없애기만 하면 사람은 어디서 넣는지 모른다."""
    assert "#/manage/bots/connections" in workspaces_page
    assert "봇 관리" in workspaces_page


def test_the_copy_no_longer_asks_for_tokens(workspaces_page):
    """안내가 화면과 어긋나면 사람은 없는 칸을 찾는다."""
    assert "봇 토큰과 앱 토큰이 모두 있어야 등록할 수 있습니다" not in workspaces_page
    assert "두 토큰을 함께 입력" not in workspaces_page


def test_the_mask_is_still_readable(workspaces_page):
    """어떤 토큰이 들어가 있는지는 계속 보여야 한다. 지우는 것은 **입력**뿐이다."""
    assert "botTokenMask" in workspaces_page and "appTokenMask" in workspaces_page


# --- Archiving 화면 (2026-09-28 사양 · B-99 2단계로 그림자 폐기) -------------------

PANEL = WEB / "components" / "ArchivingPanel.tsx"


@pytest.fixture(scope="module")
def panel() -> str:
    return PANEL.read_text(encoding="utf-8")


def test_the_panel_has_no_token_input(panel):
    """토큰 정본은 bot_connection 이다. 두 화면에서 받으면 어느 쪽이 참인지 모른다."""
    assert 'type="password"' not in panel
    assert "botToken" not in panel and "appToken" not in panel
    assert "/services/" not in panel, "옛 서비스 토큰 API 를 부르면 안 된다"


def test_the_panel_points_at_bot_management(panel):
    """칸만 없애면 사람은 어디서 넣는지 모른다."""
    assert "#/manage/bots/connections?workspace=" in panel
    assert "워크스페이스마다 별도" in panel


def test_the_modes_say_what_changes(panel):
    """`미적용` 을 「수집 안 함」 으로만 적으면 원문이 안 쌓이는 줄 안다."""
    assert "off: '미적용'" in panel
    assert "active: '운영 수집'" in panel
    assert "paused: '일시 중지'" in panel
    assert "Master 가 운영본을 기록합니다" in panel
    assert "양쪽 writer 인수 상태를 확인한 뒤에만" in panel


def test_shadow_is_only_a_legacy_label(panel):
    """그림자 수집은 폐기됐다(B-99 2단계 D6). 옛 행만 뜻을 붙여 보여 준다."""
    assert "shadow: '과거 그림자(수집 안 함)'" in panel
    assert "그림자 수집이 시작됩니다" not in panel
    assert "그림자 수집으로 돌아옵니다" not in panel
    assert "별도 shadow 경로" not in panel
    assert "shadow 검증" not in panel


def test_there_is_no_channel_id_input(panel):
    """채널 선택의 정본은 **초대**다(2026-09-29).

    ID 를 손으로 넣는 칸을 남겨 두면 초대와 목록이 다시 갈린다 — 초대했는데 안
    되는 채널과 초대를 풀었는데 남아 있는 채널이 그때 생긴다.
    """
    assert "PilotChannelAdd" not in panel
    assert "CHANNEL_ID_RE" not in panel
    assert "파일럿 채널 ID" not in panel
    assert "채널 등록" not in panel


def test_there_is_no_channel_limit(panel):
    """상한을 두면 초대했는데 안 되는 채널이 생긴다."""
    assert "PILOT_MAX_CHANNELS" not in panel
    assert "최대 5개" not in panel


def test_the_screen_says_the_invite_is_the_source(panel):
    """사람이 「여기서 골라야 하나」 를 묻지 않게 화면이 먼저 말한다."""
    assert "초대하면 자동으로 목록에 들어오고" in panel
    assert "초대가 정본입니다" in panel
    assert "채널 이름 규칙은 보지 않습니다" in panel
    assert "DM 은 수집하지" in panel


def test_the_channel_table_shows_membership_and_last_event(panel):
    """「프로세스가 떠 있다」 와 「이벤트가 들어왔다」 는 다르다(오너 지시 10)."""
    assert "참여 중" in panel and "참여 아님" in panel and "확인 전" in panel
    assert "last_event_at" in panel
    assert "아직 없음" in panel


def test_the_only_channel_action_is_hold(panel):
    """콘솔이 줄 수 있는 조작은 「그래도 이 채널은 빼 줘」 라는 예외뿐이다(지시 11)."""
    assert "수집 중지" in panel and "수집 재개" in panel
    assert "/hold`" in panel
    # 모드를 직접 고르는 손잡이는 없앴다. 남겨 두면 초대와 목록이 또 갈린다.
    assert "<select" not in panel.split("function ChannelRowView")[1]
    assert "인수 시각" not in panel


def test_an_operator_hold_survives_a_re_invite(panel):
    """끈 사람은 재초대로 되살아났다는 사실을 모른다."""
    assert "재초대해도 저절로 켜지지 않습니다" in panel


def test_the_screen_says_invitation_is_live_collection(panel):
    """초대 = 운영 수집(2026-11-18 결정). 옛 「자동 전환하지 않는다」 문구는 거짓이 됐다."""
    assert "운영 수집(writer 인수)으로는 자동 전환하지 않습니다" not in panel
    assert "초대된 채널은 운영 수집" in panel


def test_the_dangerous_switches_cannot_be_turned_on_here(panel):
    """켜는 순간 운영 원문의 모양이 바뀐다. 파일럿 화면에 그 손잡이를 두지 않는다."""
    assert "const PILOT_BLOCKED_FLAGS = ['archiver_writes_live', 'separate_attachments']" in panel
    assert "pilotBlocked" in panel
    assert "(next && pilotBlocked)" in panel, "끄는 것은 막지 않는다"


def test_there_is_no_dev_and_prod_pair(panel):
    """개발·운영을 함께 고르는 칸을 만들면 둘 다 켜는 날이 온다."""
    assert "개발" not in panel


# --- 연결 상세에서 Manifest 를 바로 본다 ----------------------------------------

def test_the_connection_detail_shows_the_manifest(bots_page):
    """별도 탭을 찾아가야만 설치 파일을 볼 수 있으면, 사람은 화면 밖에서 구해 온다."""
    assert "function ManifestBlock" in bots_page
    assert "<ManifestBlock botKey={bot.key}" in bots_page
    assert "/api/bot-manifests/${botKey}/slack_socket" in bots_page


def test_token_registration_includes_connection_verification(bots_page):
    """관리자가 저장 뒤 같은 토큰을 다시 확인하는 별도 절차를 밟지 않는다."""
    assert "Slack 신원 확인" not in bots_page
    assert "verify-identity" not in bots_page
    assert "토큰 등록과 Slack 연결 확인을 마쳤습니다" in bots_page


def test_viewing_the_manifest_is_not_an_attestation(bots_page):
    """보기·복사만으로 확인 상태가 바뀌면 그 기록은 거짓이다(§4.2)."""
    block = bots_page[bots_page.index("function ManifestBlock"):]
    block = block[:block.index("function StateChip")]

    assert "manifest-attestation" not in block
    assert "대조 기록은 Manifest 탭에서" in block
    assert "복사만으로는 대조 기록이 남지 않습니다" in block


def test_a_bot_without_a_manifest_says_so(bots_page):
    """「정본 미등록」 과 「불러오지 못함」 은 사람이 할 일이 다르다."""
    assert "정본 미등록" in bots_page
    assert "임의로 만들지 마세요" in bots_page


def test_the_manifest_tab_is_kept(bots_page):
    """전체 catalog 와 대조 이력은 탭에 남는다(요구 5)."""
    assert "Slack 앱 Manifest" in bots_page
    assert "/manage/bots/manifests" in bots_page


# --- 개발자 셀프 등록·AI 에이전트 가이드 (B-104) ------------------------------
#
# 2026-12-08 오너 결정(B-105): 봇별 독립 런타임을 쓰지 않는다. console-web 이 등록 화면
# (BotRegister)·개발 가이드(BotGuide)를 내리면서 아래 두 시험은 **옛 화면 소스에서만** 돈다.
# 배포 게이트는 운영 중인 콘솔 소스로도 이 파일을 돌리므로, 이행 기간에는 파일이 있으면
# 옛 계약을, 없으면 퇴역 계약(`test_independent_bot_creation_is_retired`)을 본다.

REGISTER_PAGE = WEB / "pages" / "BotRegister.tsx"
GUIDE_PAGE = WEB / "pages" / "BotGuide.tsx"


def test_a_developer_can_open_bot_registration():
    if not REGISTER_PAGE.exists():
        pytest.skip("B-105: 독립 실행 봇 등록 화면을 내렸다 — 퇴역 계약이 대신 본다")
    versions = (WEB / "pages" / "BotVersions.tsx").read_text(encoding="utf-8")
    register = REGISTER_PAGE.read_text(encoding="utf-8")

    assert "navigate('/manage/bots?add=1')" in versions
    assert "query.get('add') === '1'" in BOTS.read_text(encoding="utf-8")
    assert "/api/bot-registration-workspaces" in register
    assert "개발자는 본인만 선택" in register


def test_independent_bot_creation_is_retired():
    """B-105: 화면에 독립 실행 봇을 만들거나 키우는 길이 없다. 끄는 손잡이만 남는다."""
    if REGISTER_PAGE.exists():
        pytest.skip("옛 화면 소스(B-104) — 퇴역 전")
    bots = BOTS.read_text(encoding="utf-8")
    versions = (WEB / "pages" / "BotVersions.tsx").read_text(encoding="utf-8")
    app = (WEB / "App.tsx").read_text(encoding="utf-8")

    assert not GUIDE_PAGE.exists()
    assert "?add=1" not in bots + versions
    assert "/manage/bots/guide" not in app
    for retired in ("/api/bot-template.zip", "/deploy-key", "/builds/", "/approve", "'/versions'"):
        assert retired not in versions, retired
    # 끄는 쪽은 남긴다 — 돌고 있는 것을 멈출 수 없으면 퇴역이 아니라 방치다.
    assert "'/stop'" in versions
    assert "독립 실행 봇은 더 이상 만들지 않습니다" in versions


def test_the_bot_guide_starts_from_personal_github_and_ai_rules():
    if not GUIDE_PAGE.exists():
        pytest.skip("B-105: 개발 가이드를 내렸다 — profile 작성 가이드로 바뀐다")
    guide = GUIDE_PAGE.read_text(encoding="utf-8")

    assert "https://github.com/signup" in guide
    assert "AGENTS.md" in guide and "CLAUDE.md" in guide
    assert "tybot-specialist.toml" in guide
    assert "AI 에이전트" in guide
    assert "Slack 앱 Manifest는 만들지 않습니다" in guide
