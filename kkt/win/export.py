"""Export a whole chat on Windows through KakaoTalk's own 대화 내보내기, over window messages.

Route (KakaoTalk for Windows 26.10.0): Ctrl+S in a chat window opens the standard Windows
save dialog ("다른 이름으로 저장"), owned by that chat window and pre-filled with
`KakaoTalk_<YYYYMMDD>_<HHMM>_<SS>_<ms>_<room>.txt`. The file is a text
export: a title line, a saved-at line, then `--- 2026년 12월 7일 월요일 ---` day lines and
`[sender] [오후 3:15] text` messages (kkt.stats reads it).

Every step is a message to one window, like the rest of the Windows backend: Ctrl+S is
posted with Ctrl marked down in KakaoTalk's thread key state only (winapi.post_key), the
dialog's file-name box gets the full path with WM_SETTEXT, and IDOK is posted to the
dialog. Nothing comes to the front and the real keyboard and mouse are not used.

Safety: the dialog must be owned by this room's window, otherwise it is cancelled and
nothing is written. Only metadata of the file is returned - never message text.

Opt-in: KKT_ALLOW_EXPORT=1 or the file data/ALLOW_EXPORT. KKT_ALLOWED_ROOMS still applies.
"""
from __future__ import annotations

import os
import re
import time

from .. import stats
from . import kakao as K
from . import winapi as w

DIALOG_CLASS = "#32770"
NAME_COMBO_ID, NAME_EDIT_ID = 1148, 1152   # cmb13 / edt1 of the common file dialog


def enabled(data_dir: str) -> bool:
    return os.environ.get("KKT_ALLOW_EXPORT", "").lower() in ("1", "true", "yes") \
        or os.path.exists(os.path.join(data_dir, "ALLOW_EXPORT"))


def guard(room: str, data_dir: str, allowed: set[str]) -> None:
    if not enabled(data_dir):
        raise K.KakaoError("chat export is disabled: set KKT_ALLOW_EXPORT=1 for the server, or create "
                           f"{os.path.join(data_dir, 'ALLOW_EXPORT')} (it saves whole chats to disk)")
    if allowed and room not in allowed:
        raise K.KakaoError(f"{room!r} is not in KKT_ALLOWED_ROOMS {sorted(allowed)}")


def _dialogs(pid: int, owner) -> list:
    return [h for h in K._kakao_tops(pid)
            if w.class_name(h) == DIALOG_CLASS and w.visible(h) and w.owner(h) == owner]


def _name_box(dlg):
    """The file-name box: an Edit in a ComboBox under FloatNotifySink (Vista-style dialog) or in
    the ComboBox cmb13 (Explorer-style), else the plain Edit edt1."""
    edits = [e for e in w.descendants(dlg) if w.class_name(e) == "Edit"]
    for e in edits:
        combo = w.parent(e)
        if w.class_name(combo) == "ComboBox" and (
                w.class_name(w.parent(combo)) == "FloatNotifySink" or w.ctrl_id(combo) == NAME_COMBO_ID):
            return e
    return next((e for e in edits if w.ctrl_id(e) == NAME_EDIT_ID), None)


def _file_name(proposed: str, room: str) -> str:
    base = os.path.basename(proposed.strip().strip('"'))
    if not base:
        base = f"KakaoTalk_{time.strftime('%Y%m%d_%H%M_%S')}_{room}"
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", base).strip(" .")
    return base if os.path.splitext(base)[1] else base + ".txt"


def _written(path: str, since: float) -> bool:
    """KakaoTalk wrote the file after `since` and has closed it."""
    return os.path.exists(path) and os.path.getmtime(path) >= since - 1 \
        and os.path.getsize(path) > 0 and w.file_released(path)


def _owned(pid: int, owner) -> set:
    return {h for h in K._kakao_tops(pid) if w.visible(h) and w.owner(h) == owner}


def export_chat(room_h, room: str, out_dir: str, timeout: float = 120.0) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    pid = w.pid_of(room_h)
    started = time.time()
    if _dialogs(pid, room_h):
        raise K.KakaoError(f"a dialog is already open on the {room!r} window; close it first")
    steps: list[str] = []

    # Ctrl+S goes to the chat window itself; posted to the message list it does nothing.
    w.post_key(room_h, ord("S"), (w.VK_CONTROL,))
    if not K._wait(lambda: bool(_dialogs(pid, room_h)), 5.0, 0.1):
        raise K.KakaoError("Ctrl+S did not open a save dialog on the chat window")
    dlg = _dialogs(pid, room_h)[0]
    steps.append("Ctrl+S opened the save dialog")

    box = _name_box(dlg)
    if box is None:
        w.dialog_command(dlg, w.IDCANCEL)
        raise K.KakaoError("the save dialog has no file-name box; cancelled, nothing was saved")
    name = _file_name(w.get_text(box), room)
    path = os.path.join(out_dir, name)
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path, n = f"{stem} ({n}){ext}", n + 1

    w.set_text(box, path)
    owned_before = _owned(pid, room_h)
    clicked = time.time()
    w.dialog_command(dlg, w.IDOK)
    if not K._wait(lambda: not w.alive(dlg) or not w.visible(dlg), 5.0, 0.1):
        w.dialog_command(dlg, w.IDCANCEL)
        raise K.KakaoError("the save dialog did not accept the file name; cancelled, nothing was saved")
    steps.append("saved")
    # A 대화 내보내기 progress window (custom-drawn, owned by the chat window) shows the export
    # and ends on 완료되었습니다 with 폴더열기 / 확인. It is closed only once KakaoTalk has
    # released the file, so a long export is never cut short.
    if not K._wait(lambda: _written(path, clicked), timeout, 0.3):
        raise K.KakaoError(f"KakaoTalk did not finish writing {path} within {timeout:.0f}s")
    K._wait(lambda: bool(_owned(pid, room_h) - owned_before - {dlg}), 2.0, 0.1)
    progress = _owned(pid, room_h) - owned_before - {dlg}
    for h in progress:
        w.user32.PostMessageW(h, w.WM_CLOSE, 0, 0)
    if progress:
        closed = K._wait(lambda: not any(w.alive(h) and w.visible(h) for h in progress), 3.0, 0.1)
        steps.append("closed the progress window" if closed else "the progress window stayed open")

    result = stats.summarize(path)
    result.update(room=room, steps=steps, seconds=round(time.time() - started, 1))
    return result
