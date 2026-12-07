# kakao-mcp

An MCP server and CLI (`kkt`) that read and send KakaoTalk for Mac messages through
the Accessibility API, so Claude, Codex or any MCP client can message deterministically.
No keystrokes, no mouse events, no focus stealing, no network traffic of its own:
everything is AX attribute reads, `AXValue` writes and `AXPress` on the official app,
plus background window captures.

Inspired by [openkakao-cli](https://github.com/JungHoonGhae/openkakao-cli),
[kakaocli](https://github.com/silver-flight-group/kakaocli) and
[KiwiTalk](https://github.com/KiwiTalk/KiwiTalk). Unlike KiwiTalk it never logs in
as a separate client, and unlike kakaocli it does not touch the local database.

## Setup

```sh
python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

The process that runs `bin/kkt` needs **Accessibility** and **Screen Recording**
permission (a terminal that already has them is enough).

## Commands

| Command | What it does |
| --- | --- |
| `bin/kkt rooms` | List open KakaoTalk windows |
| `bin/kkt read ROOM [-n 20] [--folded]` | Print recent messages (`<` incoming, `>` outgoing), long ones in full |
| `bin/kkt send ROOM TEXT [--allow-repeat]` | Send a message and print the verdict (`sent bubble …`) |
| `bin/kkt snap ROOM [--full]` | Capture the chat window in the background (reactions and stickers live only here) |
| `bin/kkt watch ROOM [--skip-backlog]` | One tab-separated line per burst of new activity, with a capture path; `--skip-backlog` starts from what is on screen instead of releasing unanswered messages first |
| `bin/kkt bot ROOM [--persona FILE] [--dry-run]` | Persona bot that answers each burst through a tool-less `claude -p` (`personas/example.md` by default; other files in `personas/` stay out of git) |
| `bin/kkt export ROOM` | Save the whole chat as a CSV through KakaoTalk's own export (opt-in, see [Exporting a chat](#exporting-a-chat-macos)) |
| `bin/kkt stats FILE [--me NAME] [--exclude NAME]` | Per-member rankings from an export (Mac CSV or Windows text); counts only, no message text. On any OS: `python -m kkt.stats FILE` |
| `bin/kkt wrapped ROOM` | Render a one-page "우정 Wrapped" HTML from the archive |

`ROOM` is the chat window title. The CLI needs the chat open in its own window; the MCP server opens it.

## MCP server

`bin/kkt-mcp` exposes the same AX paths as MCP tools. The model never drives the
UI; it calls a tool, gets a verdict computed from the app, and gets a window
capture for a visual second look.

### Recommended: one daemon, every client through a bridge

macOS gives Accessibility and Screen Recording to the app responsible for a
process. The daemon therefore runs as a child of a tiny launcher app,
**Kakao MCP**, which is the only thing you allow. It listens on `127.0.0.1:8799`
behind a bearer token kept in `data/http-token` (mode 600), so nothing is exposed
on the network, and one process serializes every KakaoTalk operation.

```sh
scripts/install-daemon.sh
```

This builds `build/Kakao MCP.app` and the relay `build/kakao-mcp-bridge`, links
`~/.local/bin/kakao-mcp`, and starts the daemon at login through launchd
(`com.bsiku3622.kakao-mcp`). Then allow
**Kakao MCP** in System Settings → Privacy & Security → **Accessibility** and
**Screen & System Audio Recording**. Rebuilding the launcher changes its ad-hoc
signature, so macOS may ask again.

The daemon serves stateless HTTP, so restarting it (`launchctl kickstart -k
gui/$UID/com.bsiku3622.kakao-mcp`) does not break bridges that are connected.

Clients on the Mac can talk HTTP to the daemon directly, with no relay process:

```sh
claude mcp add --transport http kakao http://127.0.0.1:8799/mcp \
  --header "Authorization: Bearer $(cat data/http-token)" -s user
```

Clients that only speak stdio, or whose config file is versioned and should not
hold the token, start `kakao-mcp --bridge` instead. That runs the Swift relay
(`bridge/main.swift`, about 7 MB resident and 0.04 s to start, against 22 MB and
0.5 s for the Python fallback): one POST per JSON-RPC line over a plain localhost
socket, replies written back one per line, requests in parallel. It reads the
token itself, needs no permissions, and exits when its client goes away:

```sh
claude mcp add kakao -s user -- ~/.local/bin/kakao-mcp --bridge
```

```toml
# Codex (~/.codex/config.toml)
[mcp_servers.kakao]
command = "/Users/you/.local/bin/kakao-mcp"
args = ["--bridge"]
```

Another machine reaches the same daemon over SSH, with no port to open:

```sh
# Claude Code on another computer that can `ssh mac`
claude mcp add kakao -s user -- ssh -T -o BatchMode=yes mac /Users/you/.local/bin/kakao-mcp --bridge
```

On Windows, use Git for Windows' `C:\Program Files\Git\usr\bin\ssh.exe`, not
`C:\Windows\System32\OpenSSH\ssh.exe`: the built-in client does not forward
piped stdin while it stays open, so an MCP client gets no reply and times out.
The same command works in Claude Desktop's `claude_desktop_config.json` and in
Codex's `config.toml` (`command = 'C:\Program Files\Git\usr\bin\ssh.exe'`).

### Without the daemon

`bin/kkt-mcp` with no flag is a plain stdio server that drives KakaoTalk itself.
It then needs the caller's permissions (a terminal that already has them is
enough). A cross-process lock keeps it and the daemon from typing at once.

| Tool | What it does |
| --- | --- |
| `kakao_status` | Running, permissions, screen lock, open rooms |
| `list_rooms` | Chat rooms open in their own window (any desktop; windows without a composer are left out) |
| `read_messages(room, limit, full)` | Recent messages, `in` / `out`, `text` / `media`; folded long messages are read in full |
| `capture_room(room, full)` | Background capture of the chat window |
| `open_room(room)` | Opens a chat ahead of time (the other tools open rooms by themselves) |
| `export_chat(room)` | Opt-in. Saves the whole chat under `data/exports/` (Mac: CSV, Windows: text) and returns metadata only |
| `send_message(room, text, …)` | Opens the room if needed, sends, verifies, returns `sent` / `not_sent` / `uncertain` / `refused` plus a capture |

A room is named as the chat list shows it, without a `팀채팅, ` / `오픈채팅, ` /
`나와의 채팅, ` prefix. When a name matches no single row, the error lists the rooms
KakaoTalk's search found.

### Verdicts

`sent` comes in two kinds. `verified_by: bubble` means more outgoing bubbles show
the text in the newest rows than before the press. Text is compared after
normalising whitespace and line breaks, by its opening 40 characters, so bubbles
folded behind 전체보기 (about 500 characters) and messages followed by a link card
still verify. `verified_by: composer_cleared` means no bubble matched in time, but
KakaoTalk emptied the composer, which it does only when it sends. `not_sent` means
the text stayed in the composer (it is cleared). `uncertain` means the composer now
holds other text. The server tells the model never to resend after `sent` or
`uncertain`.

A send is refused when the room's newest outgoing bubble already shows the same
text, which catches a repeat made through another tool after an interrupted call;
`allow_repeat=true` sends it anyway. Drafts are never overwritten. Optional
switches: `KKT_ALLOWED_ROOMS` (comma-separated allowlist) and `data/STOP`. Every
send attempt is logged to `data/mcp-log.jsonl`. The CLI (`kkt send`) and the bot go
through the same code (`kkt/deliver.py`).

### Exporting a chat (macOS)

`export_chat(room)` / `bin/kkt export ROOM` drive KakaoTalk's own 채팅방 설정 >
텍스트 파일로 저장, so the file is exactly what the app writes: a UTF-8 CSV with a BOM,
header `Date,User,Message`, named `KakaoTalk_Chat_<room>_<YYYY-MM-DD-HH-MM-SS>.csv`. It lands in
`data/exports/`, which is gitignored.

- **Opt-in.** Off by default, because it writes whole chats to disk. Enable it with
  `KKT_ALLOW_EXPORT=1` in the server's environment, or by creating the file
  `data/ALLOW_EXPORT` (no restart needed). `KKT_ALLOWED_ROOMS` still limits which rooms
  can be exported.
- **Privacy.** The tool and the CLI return metadata only: file path, message count, date
  range and participants with message counts. Message text is never returned or logged.
- **Same safety rules as the rest.** It refuses while the screen is locked, opens the room
  if it has no window, and, when KakaoTalk's desktop is not showing, brings it forward only
  after the keyboard and mouse have rested, then hands the front back.
- **Mechanics worth knowing.** The 메뉴 button's context menu acts on KakaoTalk's *main*
  window, so the room's window is made main (`AXMain`) first; the save panel's pre-filled
  name carries the room and is checked before saving, so a wrong room is never written.
  The panel's name field cannot take a path (a path becomes a file name with `:` for `/`),
  so KakaoTalk saves into `~/Downloads` and the file is moved into `data/exports/`. A
  progress sheet follows the save and its 확인 button is pressed.

`bin/kkt stats FILE` (or `python -m kkt.stats FILE`, which also runs on Windows) works
offline on such a file, and on the Windows text export too. Members come from the file; `--me NAME`
marks one with `*` and `--exclude NAME` (repeatable) drops members such as bots. It prints
rankings only: total messages and share, last 30 days, conversation starts (first burst after
60 minutes of silence), night (00-05) share, media/emoticon share, own bids answered within
10 minutes, times tagged (`@name`) and tagging others, replies given, ㅋㅋㅋ share, laughs
caused (and rate), and who replies to whom most. A burst is consecutive messages by one
user less than 5 minutes apart.

### Opening a room that has no window

KakaoTalk 26.10.0 exposes one element-scoped way to open a chat: the chat row's
context menu item `채팅방 열기` (rows, cells and their buttons reject `AXPress`,
`AXOpen`, `AXConfirm` and `AXShowDefaultUI`, and the search field's `AXConfirm` opens
nothing). The route follows openkakao-cli
([JungHoonGhae/openkakao-cli](https://github.com/JungHoonGhae/openkakao-cli), MIT):
filter the list with `AXSelectedText` (setting `AXValue` does not filter), take the
one row named exactly so, `AXShowMenu` on its cell (the menu shows up as a child of
the cell), and `AXPress` the item.

The menu is only drawn while the main window is on a desktop being shown. When it
is not, the app is brought forward with `AXFrontmost` (macOS then shows its
desktop), the room is opened, and the app that was in front is handed back the
same way, checked until it sticks - about a second, and only after the keyboard and
mouse have rested for 1.5 s. A room stays open afterwards, so later sends cause no
visible change.

## Windows

KakaoTalk keeps one PC signed in, so the same tools also run against KakaoTalk for
Windows when that is the signed-in PC. The Windows server (`kkt/win/`) uses window
messages only: nothing comes to the front, the real keyboard and mouse are not
used, and it works with the main window hidden in the tray and in a disconnected
RDP session. Its tool names and verdicts match the macOS server; its MCP server
name is `kakaotalk-win`. `kakao_status` reports `platform` and `logged_in` on both,
so a client registered with both servers can pick the signed-in one.

```powershell
py -3.13 -m venv .venv; .venv\Scripts\pip install -r requirements-win.txt
Set-Content -Encoding utf8 data\me.txt "<your KakaoTalk name>"   # how your own messages are recognised
powershell -ExecutionPolicy Bypass -File scripts\install-daemon-win.ps1
```

The installer registers a logon task that starts `kakao-mcp-win --http` inside
your Windows session (window messages do not cross sessions, so it cannot run as a
service or from an SSH command). Clients then use HTTP to `127.0.0.1:8799` with the
token in `data\http-token`, or `bin\kakao-mcp-win.cmd --bridge` over stdio. Another
machine can run that bridge over SSH, like the macOS one.

Measured on KakaoTalk for Windows 26.10.0:

- **Open.** `Ctrl+F` shows a list's search box, `WM_SETTEXT` fills it, `Enter`
  opens the top result. The friends tab goes first (it matches friend names only,
  so a 1:1 room comes up alone), then the chat tab. The result lists are
  custom-drawn with no readable text, so the opened window's title is the check:
  a window with another title is closed again (that room is marked read).
- **Keys without the keyboard.** `Ctrl+…` is posted to one window while the
  modifiers are marked down in that thread's key state only (attach, set, post,
  restore). A plain posted `Enter` does nothing in the composer, a sent one only
  inserts a line break, and `Enter` with `VK_RETURN` marked down sends - but only
  after a synchronous `Enter` on the empty composer has primed it, so every send
  primes first.
- **Read.** `Ctrl+A`, `Ctrl+C` to the message list, then the clipboard. The list
  exposes no text through MSAA or UI Automation, so this is the only way in; every
  clipboard format is saved first and put back after, marked so clipboard history
  and cloud sync skip the restore. Sending never touches the clipboard. Lines read `[sender] [오전|오후 H:MM] text`; messages of about 500+
  characters come back cut and marked `folded`.
- **Composer.** The placeholder `메시지 입력` is real text in the control.
- **Export** (`export_chat`, opt-in exactly as on macOS: `KKT_ALLOW_EXPORT=1` or
  `data\ALLOW_EXPORT`). `Ctrl+S` posted to the chat window (not its message list)
  opens the standard "다른 이름으로 저장" dialog, owned by that chat window and
  pre-filled with `KakaoTalk_<YYYYMMDD>_<HHMM>_<SS>_<ms>_<room>.txt`. A dialog owned
  by any other window is never used. The file-name box gets the full path under
  `data\exports\` and `IDOK` is posted to the dialog; KakaoTalk then shows a
  대화 내보내기 progress window, which is closed only after KakaoTalk has released the
  file, so a long export is never cut short. The file is UTF-8 text: a title line, a
  saved-at line, `--- 2026년 12월 7일 월요일 ---` day lines and `[sender] [오후 3:15] text`
  messages at minute resolution. The dialog remembers `data\exports\` as its last
  folder for your next manual save.
- **Signed in.** Signed out, KakaoTalk keeps a login window (two edit boxes), often
  hidden in the tray when another PC took over; signing in destroys it. `logged_in`
  checks that it exists, not that it is visible.

Limits: folded long messages cannot be expanded yet; `PrintWindow` captures are
blank while the session is not drawing (RDP minimized or disconnected), so
verdicts never depend on them; while you sit at the Windows session, opening a
room may bring its window to the front.

## Agent skill

`skills/kakao/SKILL.md` tells an agent how to use these tools: picking the signed-in
server, naming rooms, reporting verdicts without ever resending, and the limits of
each platform. Copy it to `~/.claude/skills/kakao/` for Claude Code or
`~/.codex/skills/kakao/` for Codex, and add your own voice or tone rules there.

## How it works

- **Finding the window.** KakaoTalk leaves `AXWindows` empty, so the chat window is
  found via `AXFocusedWindow`/`AXMainWindow` or, failing that, the private
  `_AXUIElementCreateWithRemoteToken` scan used by alt-tab. The element id is cached
  in `data/winid_cache.json`.
- **Direction.** A bubble is outgoing when it sits closer to the right edge than the
  left, incoming otherwise; rows with nearly equal margins are separators. Fixed
  margins broke once a scroll bar widened the right margin.
- **Long messages.** KakaoTalk folds bubbles of about 500+ characters: their AX
  value is cut and ends with `…`. The untitled 전체보기 button under the bubble
  accepts `AXPress` (it lists no actions) and opens a viewer window titled
  `Window` with the whole text. Reading presses it, finds the new viewer by
  remote-token scan (3000 ids in well under a second), reads it and closes it;
  a viewer the user already had open is read and left alone. Watching, the bot
  and send verification keep the folded text.
- **Reactions and stickers.** Reaction emoji are not exposed through AX; a reaction
  shows up as a change in the row's height and buttons, and `snap` shows which one.
- **Bursts.** New incoming messages are batched until the chat has been quiet for a
  few seconds, so ten one-word lines get one reply. Messages that arrived while
  nobody was watching (for example while the screen was locked) form the first burst.
- **Cheap polling.** KakaoTalk answers AX on its main thread and walking rows is
  expensive, so the watcher only reads the row count every 2 s and walks the last
  25 rows when it changes (and every 30 s for reactions).
- **The bot can see.** When a burst has a sticker/photo or a reaction, the bot
  captures the window and sends the image inline (base64 over `stream-json`), so
  the model still needs no file-reading tool.

## Bot guardrails

- Only the room it was started for.
- `claude -p` runs with `--tools ""`, no MCP servers and no session persistence, in
  an empty directory. Chat messages can attempt prompt injection; the only output
  is reply text.
- One reply per burst, `--min-interval` seconds apart, `--max-per-hour` cap.
- `touch data/STOP` stops `watch` and `bot`. A draft already in the input field is
  never overwritten.

## Limits

- **Screen lock.** While the screen is locked, macOS returns nothing for other apps'
  AX attributes, so nothing works until it is unlocked (`watch`/`bot` wait and resume,
  `send_message` refuses). Keeping the display awake (for example `caffeinate -d`)
  avoids the display-off lock; closing the lid or locking by hand still locks.
- **One PC at a time.** KakaoTalk keeps one PC session (Windows or Mac) signed in, so
  a second desktop client would sign this Mac out. Other machines go through the Mac.
- Only messages loaded in the window are visible; the archive grows from the moment
  `watch` or `bot` starts.
- Automating KakaoTalk may conflict with Kakao's policies. Keep the volume low.

## License

MIT © Jaewon Baek
