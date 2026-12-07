"""Export a whole chat through KakaoTalk's own "텍스트 파일로 저장", driven over AX.

Route (measured on KakaoTalk 26.10.0): the chat window's 메뉴 button shows a context menu
(a child of the button) whose 채팅방 설정 item opens a settings window titled "Window"; its
텍스트 파일로 저장 button opens an NSSavePanel sheet whose name field is pre-filled with
`KakaoTalk_Chat_<room>_<timestamp>`. The file is a UTF-8 (BOM) CSV: `Date,User,Message`. A progress sheet follows the save and ends
with a 확인 button. The save location cannot be chosen (see _save_from): it lands in ~/Downloads
and is moved into data/exports/.

Pitfalls the code guards against:
- The menu acts on KakaoTalk's *main* window, not on the window whose button was pressed. Without
  `AXMain` first, the settings window (and the save panel) belong to whichever chat was last in
  front. The save panel's pre-filled name carries the room, so it is checked before saving.
- The menu is only drawn while the chat window is on a desktop being shown; the same
  bring-forward / hand-back as `open_chat` applies, after the keyboard and mouse have rested.
- Only the metadata of the file is ever returned - never message text.

Opt-in: `KKT_ALLOW_EXPORT=1` or the file `data/ALLOW_EXPORT`. `allowed_rooms` still applies.
"""
from __future__ import annotations

import os
import shutil
import time

import ApplicationServices as AS
import Quartz

from . import stats
from .ax import Chat, KakaoError, attr, find, list_windows, nfc, screen_locked
from .open_chat import _set_frontmost, _wait, _wait_idle, focused_pid, open_chat

SETTINGS_TITLE = "Window"
SETTINGS_MARK = "채팅방 설정"
MENU_BUTTON = "메뉴"
SAVE_BUTTON = "텍스트 파일로 저장"
SAVE_SECTION = "대화 내용 저장"   # some settings layouts have one scroll list with a plain 저장 button here


def enabled(data_dir: str) -> bool:
    return os.environ.get("KKT_ALLOW_EXPORT", "").lower() in ("1", "true", "yes") \
        or os.path.exists(os.path.join(data_dir, "ALLOW_EXPORT"))


def guard(room: str, data_dir: str, allowed: set[str]) -> None:
    if not enabled(data_dir):
        raise KakaoError("chat export is disabled: set KKT_ALLOW_EXPORT=1 for the process, or create "
                         f"{os.path.join(data_dir, 'ALLOW_EXPORT')} (it saves whole chats to disk)")
    if allowed and room not in allowed:
        raise KakaoError(f"{room!r} is not in KKT_ALLOWED_ROOMS {sorted(allowed)}")


def _settings_windows(chat: Chat) -> dict[int, object]:
    """Settings windows on a shown desktop, keyed by window-server id. A new window's AX element
    id is not stable (a token scan misses it), so each on-screen "Window" is hit-tested at its
    centre and walked up to its AXWindow."""
    app = AS.AXUIElementCreateApplication(chat.pid)
    out = {}
    for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []:
        if w.get("kCGWindowOwnerPID") != chat.pid or w.get("kCGWindowName") != SETTINGS_TITLE or w.get("kCGWindowLayer") != 0:
            continue
        b = w["kCGWindowBounds"]
        err, hit = AS.AXUIElementCopyElementAtPosition(app, b["X"] + b["Width"] / 2, b["Y"] + b["Height"] / 2, None)
        for _ in range(8):
            if hit is None or attr(hit, "AXRole") == "AXWindow":
                break
            hit = attr(hit, "AXParent")
        if hit is not None and nfc(attr(hit, "AXTitle")) == SETTINGS_TITLE and \
                find(hit, lambda e: attr(e, "AXValue") == SETTINGS_MARK) is not None:
            out[int(w["kCGWindowNumber"])] = hit
    return out


def _sheet(win):
    return next((k for k in attr(win, "AXChildren") or [] if attr(k, "AXRole") == "AXSheet"), None)


def _press(el) -> None:
    AS.AXUIElementPerformAction(el, "AXPress")


def _hand_back(front_before: int | None, pid: int) -> str:
    if not front_before or front_before == pid:
        return ""
    for _ in range(4):
        time.sleep(0.3)
        _set_frontmost(front_before)
        if _wait(lambda: focused_pid() == front_before, 1.5) and \
                not _wait(lambda: focused_pid() != front_before, 0.6):
            return "handed the front back"
    return "could not hand the front back"


def _open_settings(win) -> None:
    button = find(win, lambda e: attr(e, "AXDescription") == MENU_BUTTON)
    if button is None:
        raise KakaoError("the chat window has no 메뉴 button")
    _press(button)
    menu = None
    end = time.time() + 2
    while menu is None and time.time() < end:
        time.sleep(0.05)
        menu = next((k for k in attr(button, "AXChildren") or [] if attr(k, "AXRole") == "AXMenu"), None)
    if menu is None:
        raise KakaoError("the 메뉴 context menu did not appear")
    item = next((i for i in attr(menu, "AXChildren") or [] if nfc(attr(i, "AXTitle")) == SETTINGS_MARK), None)
    if item is None:
        AS.AXUIElementPerformAction(menu, "AXCancel")
        raise KakaoError("the 메뉴 has no 채팅방 설정 item")
    _press(item)


def _section_save(settings):
    """The 저장 button right after the 「대화 내용 저장」 label, in the layout without tabs."""
    for area in [k for k in attr(settings, "AXChildren") or [] if attr(k, "AXRole") == "AXScrollArea"]:
        seen = False
        for k in attr(area, "AXChildren") or []:
            if attr(k, "AXRole") == "AXStaticText" and nfc(attr(k, "AXValue")) == SAVE_SECTION:
                seen = True
            elif seen and attr(k, "AXRole") == "AXButton":
                return k if attr(k, "AXTitle") == "저장" else None
    return None


def _save_from(settings, room: str, out_dir: str) -> tuple[str | None, str | None]:
    """Press 텍스트 파일로 저장 in a settings window and save into out_dir when the save panel's
    proposed name carries `room`. Returns (path, None), or (None, proposed name) for another room."""
    _dismiss_done(settings)   # a finished-export sheet left over from an interrupted run
    find_save = lambda: find(settings, lambda e: attr(e, "AXTitle") == SAVE_BUTTON)
    save = find_save()
    if save is None:   # another settings tab is showing; the tabs are the untitled buttons on the left
        for tab in [k for k in attr(settings, "AXChildren") or []
                    if attr(k, "AXRole") == "AXButton" and not attr(k, "AXTitle") and attr(k, "AXSubrole") is None]:
            _press(tab)
            if _wait(lambda: find_save() is not None, 1.0, 0.1):
                save = find_save()
                break
    if save is None:
        save = _section_save(settings)
    if save is None:
        raise KakaoError("the settings window has no 텍스트 파일로 저장 button")
    _press(save)
    sheet = None
    end = time.time() + 5
    while sheet is None and time.time() < end:
        time.sleep(0.15)
        sheet = _sheet(settings)
    if sheet is None:
        raise KakaoError("the save panel did not open")
    field = find(sheet, lambda e: attr(e, "AXIdentifier") == "saveAsNameTextField")
    ok = find(sheet, lambda e: attr(e, "AXIdentifier") == "OKButton")
    cancel = find(sheet, lambda e: attr(e, "AXIdentifier") == "CancelButton")
    proposed = nfc(attr(field, "AXValue"))
    if not proposed.startswith(f"KakaoTalk_Chat_{room}_"):
        _press(cancel)
        _wait(lambda: _sheet(settings) is None, 3, 0.1)
        return None, proposed
    where = find(sheet, lambda e: attr(e, "AXIdentifier") == "where popup")
    if nfc(attr(where, "AXValue")) not in ("다운로드", "Downloads"):
        _press(cancel)
        raise KakaoError(f"the save panel proposes {attr(where, 'AXValue')!r}, not Downloads; nothing was saved")
    # The name field takes a name only: a path typed (or set) there is flattened into the file
    # name with ":" for "/". So KakaoTalk saves into Downloads and the file is moved afterwards.
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    produced = os.path.join(downloads, proposed + ".csv")
    started = time.time() - 1
    _press(ok)
    if not _wait(lambda: os.path.exists(produced) and os.path.getmtime(produced) >= started, 20, 0.2):
        raise KakaoError(f"KakaoTalk did not write {produced}")
    # A progress sheet follows and turns into "완료" with a 확인 button that has to be pressed.
    if not _wait(lambda: _dismiss_done(settings), 20, 0.3):
        raise KakaoError("the export-finished sheet did not appear or could not be dismissed")
    size = -1
    while size != os.path.getsize(produced):   # let a large file finish
        size = os.path.getsize(produced)
        time.sleep(0.4)
    path = os.path.join(out_dir, os.path.basename(produced))
    shutil.move(produced, path)
    return path, None


def _dismiss_done(settings) -> bool:
    """Press 확인 on the sheet shown after an export; True once no sheet is left."""
    sheet = _sheet(settings)
    if sheet is None:
        return True
    done = find(sheet, lambda e: attr(e, "AXRole") == "AXButton" and attr(e, "AXTitle") == "확인")
    if done is not None:
        _press(done)
        time.sleep(0.3)
    return _sheet(settings) is None


def export_chat(room: str, cache_path: str, out_dir: str) -> dict:
    room = nfc(room)
    if screen_locked():
        raise KakaoError("screen is locked; AX is unavailable until it is unlocked")
    os.makedirs(out_dir, exist_ok=True)
    steps: list[str] = []
    chat = Chat(room, cache_path)
    if chat.window() is None:
        open_chat(room, cache_path)
        chat = Chat(room, cache_path)
        steps.append("opened the room")
    win = chat.require_window()
    pid = chat.pid
    app = AS.AXUIElementCreateApplication(pid)
    prev_main = attr(app, "AXMainWindow")
    front_before, switched, settings, started, path = focused_pid(), False, None, time.time(), None
    try:
        if not any(w["title"] == room and w["onscreen"] for w in list_windows(pid)):
            _wait_idle()
            front_before = focused_pid()
            _set_frontmost(pid)
            switched = True
            if not _wait(lambda: any(w["title"] == room and w["onscreen"] for w in list_windows(pid)), 3):
                raise KakaoError(f"KakaoTalk came forward but the {room!r} window did not show")
            time.sleep(0.45)
            steps.append("brought KakaoTalk's desktop forward")
        AS.AXUIElementSetAttributeValue(win, "AXMain", True)
        AS.AXUIElementSetAttributeValue(win, "AXFocused", True)
        if not _wait(lambda: nfc(attr(attr(app, "AXMainWindow"), "AXTitle")) == room, 2):
            raise KakaoError(f"could not make {room!r} KakaoTalk's main window")

        # Settings windows only exist for AX while their desktop is shown, and the menu item
        # toggles one that is already up - so look first, and open one only when none is.
        existing = _settings_windows(chat)
        if not existing:
            _open_settings(win)
            end = time.time() + 5
            while not existing and time.time() < end:
                time.sleep(0.15)
                existing = _settings_windows(chat)
            if not existing:
                raise KakaoError("the 채팅방 설정 window did not open")
            steps.append("opened 채팅방 설정")
        wrong = []
        for sw in existing.values():
            path, other = _save_from(sw, room, out_dir)
            if path:
                settings = sw
                break
            wrong.append(other)
        if path is None:
            raise KakaoError(f"no 채팅방 설정 window belongs to {room!r} (save panels offered {wrong}); nothing was saved")
        steps.append("saved")
    finally:
        if settings is not None:
            close = attr(settings, "AXCloseButton")
            if close is not None:
                _press(close)
        if prev_main is not None and nfc(attr(prev_main, "AXTitle")) != room:
            AS.AXUIElementSetAttributeValue(prev_main, "AXMain", True)
        if switched:
            steps.append(_hand_back(front_before, pid))
    result = stats.summarize(path)
    result.update(room=room, steps=[s for s in steps if s], seconds=round(time.time() - started, 1))
    return result
