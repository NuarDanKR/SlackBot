"""첨부 정본 경로 목록 — 채널(범위)별 파일 가족과 그 revision 파일(B-111 P0-7).

## 왜 필요했나

첨부 lane 은 질문마다 「보이는 채널의 첨부 중 색인에 한 줄도 없는 파일」 을 찾는다
(`ArchiveStore._attachment_index_missing`). 예전에는 그때마다 아카이브의 **모든** 첨부 정본을
glob 으로 열거하고 파일마다 `Path.resolve()` 로 채널을 가렸다. 이어서 `iter_evidence` 가
같은 열거와 `resolve()` 를 한 번 더 했다. 합성 3,000장 범위(채널 30 × 100장)에서 한 질문의
첨부 lane 이 8~40초였다 — 거의 전부가 경로 열거·`resolve()` 였다(본문은 캐시에 있었다).

## 무엇을 기억하나 — 디렉터리 목록뿐

기억하는 것은 **디렉터리 이름 목록**이다. 본문·권한 판정은 기억하지 않는다.

- 범위(`workspace`, `channel_id`) → 첨부 컨테이너 디렉터리 → 파일 가족 디렉터리 → `*.md` 이름
- 목록은 디렉터리 `mtime_ns` 로 확인한다. 파일이 생기거나 지워지면(새 revision·새 첨부) 그
  디렉터리의 `mtime` 이 바뀌고, 그 자리에서 다시 읽는다. 그래서 **새 revision 을 못 본 채 옛
  판을 최신으로 고르는 일**(옛 성공판 부활)이 캐시 때문에 생기지 않는다
- 바뀐 지 `RACY_NS` 가 안 된 디렉터리는 기억하지 않는다. 파일 시각의 눈금이 거칠면(리눅스
  jiffy) 같은 눈금 안의 두 번째 변경이 `mtime` 을 바꾸지 않는다 — git 의 racy 판정과 같은 이유다

## 권한

이 목록은 **권한 판정이 아니다.** 호출부가 요청자의 현재 보이는 채널(`visible_channel_docs`)로
범위를 먼저 정하고, 그 범위의 컨테이너만 연다. 읽은 문서는 다시 `visible_predicate` 로
거른다. 캐시에 남은 다른 사람의 범위가 이 요청에 섞일 길이 없다 — 범위는 매번 새로 받는다.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

#: 이보다 최근에 바뀐 디렉터리는 목록을 기억하지 않는다(ns). 같은 시각 눈금 안의 두 번째
#: 변경을 놓치지 않기 위해서다.
RACY_NS = 2_000_000_000


def _mtime_ns(path: str) -> int | None:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _list(path: str, *, dirs: bool) -> tuple[str, ...]:
    try:
        with os.scandir(path) as entries:
            out = []
            for entry in entries:
                try:
                    if dirs:
                        wanted = entry.is_dir()
                    else:
                        wanted = entry.name.endswith(".md") and entry.is_file()
                    if wanted:
                        out.append(entry.name)
                except OSError:
                    continue
            return tuple(sorted(out))
    except OSError:
        return ()


class AttachmentInventory:
    """범위별 첨부 파일 가족 목록. 스레드 안전 — 공유 저장소 인스턴스에 얹힌다.

    경로는 안에서 문자열로 다룬다. 파일 수천 장에서 `Path` 객체를 만들고 문자열로 되돌리는
    비용이 디렉터리 확인 비용보다 컸다(합성 3,000장 측정).
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self._root = str(self.root)
        self._lock = threading.Lock()
        self._listings: dict[tuple[str, bool], tuple[int, tuple[str, ...]]] = {}
        #: 누적 계수(감사·성능 시험). 경로는 담지 않는다.
        self.listed = 0
        self.reused = 0

    # --- 디렉터리 하나 ---------------------------------------------------------

    def _children(self, path: str, *, dirs: bool) -> tuple[str, ...]:
        key = (path, dirs)
        mtime = _mtime_ns(path)
        if mtime is None:
            with self._lock:
                self._listings.pop(key, None)
            return ()
        with self._lock:
            kept = self._listings.get(key)
        if kept is not None and kept[0] == mtime:
            self.reused += 1
            return kept[1]
        names = _list(path, dirs=dirs)
        self.listed += 1
        with self._lock:
            if time.time_ns() - mtime >= RACY_NS:
                self._listings[key] = (mtime, names)
            else:
                self._listings.pop(key, None)
        return names

    # --- 범위 → 컨테이너 -------------------------------------------------------

    def _containers(self, scopes) -> list[tuple[tuple[str, str], str, str]]:
        """보이는 범위의 첨부 컨테이너 `(범위, 절대 경로, 뿌리 기준 상대 경로)`.

        범위 밖 채널의 컨테이너는 열지 않는다.
        """
        wanted = {(str(ws), str(ch)) for ws, ch in scopes or () if ws and ch}
        if not wanted:
            return []
        out: list[tuple[tuple[str, str], str, str]] = []
        join = os.path.join
        for ws in sorted({ws for ws, _ in wanted}):
            # 표준 배치: workspaces/<ws>/channels/<채널>/attachments/<file>/<rev>.md
            channels_dir = join(self._root, "workspaces", ws, "channels")
            for name in self._children(channels_dir, dirs=True):
                scope = (ws, name.split("__", 1)[0])
                if scope in wanted:
                    out.append(
                        (
                            scope,
                            join(channels_dir, name, "attachments"),
                            f"workspaces/{ws}/channels/{name}/attachments",
                        )
                    )
            # 전환 배치: <ws>/<채널>__<이름>/archive/attachments/<file>/<rev>.md
            shadow_dir = join(self._root, ws)
            for name in self._children(shadow_dir, dirs=True):
                if "__" not in name:
                    continue
                scope = (ws, name.split("__", 1)[0])
                if scope in wanted:
                    out.append(
                        (
                            scope,
                            join(shadow_dir, name, "archive", "attachments"),
                            f"{ws}/{name}/archive/attachments",
                        )
                    )
        return out

    # --- 공개 -----------------------------------------------------------------

    def families(self, scopes) -> dict[tuple[str, str, str], list[tuple[str, str]]]:
        """보이는 범위의 파일 가족 → revision 파일 전부 `(절대 경로, 뿌리 기준 상대 경로)`.

        가족 열쇠는 `attachment_reader._family_key` 와 같은 (workspace, channel_id, file_id) 다.
        같은 첨부가 두 배치(표준·전환)에 함께 있으면 둘 다 넘겨야 최신 판을 고를 수 있다.
        상대 경로는 색인(`search_index.rel_path`)과 같은 모양(`/` 구분)이다.
        """
        out: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
        join = os.path.join
        for (ws, ch), container, prefix in self._containers(scopes):
            for family in self._children(container, dirs=True):
                family_dir = join(container, family)
                names = self._children(family_dir, dirs=False)
                if names:
                    out.setdefault((ws, ch, family), []).extend(
                        (join(family_dir, n), f"{prefix}/{family}/{n}") for n in names
                    )
        return out
