"""Offline rankings from a KakaoTalk chat export. Prints aggregates only - never message text.

Reads both export formats: the Mac CSV (`Date,User,Message`, second resolution) and the
Windows text file (`[User] [오후 3:15] text` under `--- 2026년 12월 7일 월요일 ---` lines,
minute resolution). Members come from the User column / the bracketed sender. A "burst" is
consecutive messages by one user with gaps under 5 minutes; every conversational metric
works on bursts.

    python -m kkt.stats EXPORT [--me NAME] [--exclude NAME]   (any OS; bin/kkt stats on a Mac)
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import re
import sys

LAUGH = re.compile(r"ㅋ{3,}")
MEDIA = re.compile(r"^(사진|이모티콘|동영상)$|^사진 \d+장$")
BURST_GAP = 300          # seconds between messages of one burst
START_SILENCE = 3600     # silence before a message counts as starting a conversation
REPLY_WINDOW = 600       # a burst answering the previous speaker within this is a reply
LAUGH_WINDOW = 300       # others' laugh within this after my burst counts as caused by it
FORMAT = "%Y-%m-%d %H:%M:%S"

# Windows "대화 내보내기" text (Korean UI)
_WIN_DAY = re.compile(r"^-+ (\d{4})년 (\d{1,2})월 (\d{1,2})일 \S+요일 -+$")
_WIN_HEAD = re.compile(r"^\[(.+?)\] \[(오전|오후) (\d{1,2}):(\d{2})\] ?(.*)$")
_WIN_SYSTEM = re.compile(r"(님이 들어왔습니다|님이 나갔습니다|님을 초대했습니다|님을 내보냈습니다|"
                         r"메시지가 삭제되었습니다|관리자가 메시지를 가렸습니다)\.?$")


def _read_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def load(path: str) -> list[tuple[dt.datetime, str, str]]:
    """(time, user, message) rows of a Mac CSV or a Windows text export, oldest first."""
    text = _read_text(path)
    if not text.startswith("Date,User,Message"):
        return _load_windows(text, path)
    return _load_csv(path)


def _load_windows(text: str, path: str) -> list[tuple[dt.datetime, str, str]]:
    rows: list[list] = []
    day, cur = None, None
    for line in text.replace("\r\n", "\n").split("\n"):
        m = _WIN_DAY.match(line.strip())
        if m:
            day, cur = dt.date(*map(int, m.groups())), None
            continue
        m = _WIN_HEAD.match(line)
        if m and day is not None:
            user, ampm, h, mi, msg = m.groups()
            h = int(h) % 12 + (12 if ampm == "오후" else 0)
            cur = [dt.datetime.combine(day, dt.time(h, int(mi))), user, msg]
            rows.append(cur)
        elif _WIN_SYSTEM.search(line.strip()):
            cur = None
        elif cur is not None:
            cur[2] += "\n" + line
    if day is None:
        raise ValueError(f"{path}: neither a KakaoTalk CSV (Date,User,Message) nor a Windows text export "
                         "(no '--- YYYY년 M월 D일 요일 ---' line; only the Korean UI format is read)")
    return [(t, u, m.rstrip("\n")) for t, u, m in rows]


def _load_csv(path: str) -> list[tuple[dt.datetime, str, str]]:
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        r = csv.reader(f)
        next(r, None)
        for row in r:
            if len(row) < 3 or not row[0] or not row[1]:
                continue
            try:
                rows.append((dt.datetime.strptime(row[0], FORMAT), row[1], row[2]))
            except ValueError:
                continue
    return rows


def _bursts(rows):
    out, cur = [], None
    for t, u, m in rows:
        if cur and cur["u"] == u and (t - cur["end"]).total_seconds() < BURST_GAP:
            cur["end"] = t
            cur["msgs"].append(m)
        else:
            if cur:
                out.append(cur)
            cur = {"u": u, "start": t, "end": t, "msgs": [m]}
    if cur:
        out.append(cur)
    return out


def summarize(path: str) -> dict:
    """Metadata of an export: path, message count, date range, participants with counts."""
    rows = load(path)
    counts = collections.Counter(u for _, u, _ in rows)
    return {
        "path": path,
        "messages": len(rows),
        "first": f"{rows[0][0]:%Y-%m-%d %H:%M:%S}" if rows else None,
        "last": f"{rows[-1][0]:%Y-%m-%d %H:%M:%S}" if rows else None,
        "participants": [{"name": u, "messages": c} for u, c in counts.most_common()],
    }


def compute(rows, exclude=()):
    """Per-member counters and the reply table. Rows by excluded users are dropped first."""
    rows = [r for r in rows if r[1] not in set(exclude)]
    if not rows:
        return None
    users = sorted({u for _, u, _ in rows})
    last30 = rows[-1][0] - dt.timedelta(days=30)
    M = {u: collections.Counter() for u in users}
    for t, u, m in rows:
        M[u]["msgs"] += 1
        if t >= last30:
            M[u]["msgs30"] += 1
        if 0 <= t.hour < 5:
            M[u]["night"] += 1
        if MEDIA.match(m):
            M[u]["media"] += 1
        if LAUGH.search(m):
            M[u]["laugh"] += 1
        for v in users:
            if v != u and "@" + v in m:
                M[v]["tagged"] += 1
                M[u]["tagging"] += 1

    bursts = _bursts(rows)
    replied_by = {u: collections.Counter() for u in users}
    for i, b in enumerate(bursts):
        u = b["u"]
        prev = bursts[i - 1] if i else None
        if prev is None or (b["start"] - prev["end"]).total_seconds() >= START_SILENCE:
            M[u]["starts"] += 1
        if prev is not None and prev["u"] != u and (b["start"] - prev["end"]).total_seconds() <= REPLY_WINDOW:
            M[u]["replies_given"] += 1
            replied_by[prev["u"]][u] += 1
        else:
            M[u]["bids"] += 1
            nb = bursts[i + 1] if i + 1 < len(bursts) else None
            if nb and nb["u"] != u and (nb["start"] - b["end"]).total_seconds() <= REPLY_WINDOW:
                M[u]["bids_answered"] += 1
        end = b["end"] + dt.timedelta(seconds=LAUGH_WINDOW)
        j, got = i + 1, False
        while j < len(bursts) and bursts[j]["start"] <= end:
            if bursts[j]["u"] == u:
                break
            if any(LAUGH.search(x) for x in bursts[j]["msgs"]):
                got = True
                break
            j += 1
        M[u]["bursts"] += 1
        M[u]["laughs_caused"] += got
    return {"users": users, "M": M, "replied_by": replied_by, "rows": rows}


def _pct(a, b):
    return a / b * 100 if b else 0.0


def render(res, me: str | None = None, top_replies: int = 2) -> str:
    users, M = res["users"], res["M"]
    total = sum(M[u]["msgs"] for u in users)
    rows = res["rows"]
    mark = lambda u: f"{u} *" if u == me else u
    out = [f"messages {total}  members {len(users)}  {rows[0][0]:%Y-%m-%d} -> {rows[-1][0]:%Y-%m-%d}"]

    def col(name, f, fmt="{}"):
        out.append(f"\n## {name}")
        for rank, u in enumerate(sorted(users, key=f, reverse=True), 1):
            out.append(f"{rank}\t{mark(u)}\t{fmt.format(f(u))}")

    col("total messages", lambda u: M[u]["msgs"])
    col("share of messages", lambda u: _pct(M[u]["msgs"], total), "{:.1f}%")
    col("messages, last 30 days", lambda u: M[u]["msgs30"])
    col("conversation starts (first burst after 60 min of silence)", lambda u: M[u]["starts"])
    col("night share (00-05)", lambda u: _pct(M[u]["night"], M[u]["msgs"]), "{:.0f}%")
    col("media / emoticon share", lambda u: _pct(M[u]["media"], M[u]["msgs"]), "{:.0f}%")
    col("own bids answered within 10 min", lambda u: _pct(M[u]["bids_answered"], M[u]["bids"]), "{:.0f}%")
    col("times tagged", lambda u: M[u]["tagged"])
    col("times tagging others", lambda u: M[u]["tagging"])
    col("replies given", lambda u: M[u]["replies_given"])
    col("ㅋㅋㅋ share of own messages", lambda u: _pct(M[u]["laugh"], M[u]["msgs"]), "{:.0f}%")
    col("laughs caused (others' ㅋㅋㅋ within 5 min after my burst)", lambda u: M[u]["laughs_caused"])
    col("laugh rate (laughs caused / bursts)", lambda u: _pct(M[u]["laughs_caused"], M[u]["bursts"]), "{:.0f}%")

    out.append("\n## who replies to whom most (top answerers of each member)")
    for u in users:
        top = res["replied_by"][u].most_common(top_replies)
        out.append(f"{mark(u)}\t" + (", ".join(f"{v} {c}" for v, c in top) or "-"))
    return "\n".join(out)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="python -m kkt.stats", description="Per-member rankings from a "
                                "KakaoTalk export (Mac CSV or Windows text); counts only, no message text.")
    p.add_argument("export"); p.add_argument("--me", help="member to mark with *")
    p.add_argument("--exclude", action="append", default=[], metavar="NAME",
                   help="leave a member out (repeatable, e.g. a bot)")
    a = p.parse_args(argv)
    res = compute(load(a.export), exclude=a.exclude)
    if res is None:
        sys.exit("no messages left to count")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")   # a Windows console defaults to the ANSI code page
    print(render(res, me=a.me))


if __name__ == "__main__":
    main()
