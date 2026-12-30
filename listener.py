#!/usr/bin/env python3
"""Scout listener: phone -> Tailscale -> here -> headless Claude in your notes folder -> JSON back.
Every call is logged to ~/.local/share/claude-log/chats.db (table ledger).

POST /ask     {"q": "...", "source": "iphone", "mode": "voice|text", "session_id": optional, "images": [base64 jpeg] optional}
              -> {answer, error, session_id, ms, ok, model, cost_usd, kind: answer|question|confirm, options: [...],
                  action: {"id", "summary"} | null}. Phone runs are read-only-ish (see PHONE_TOOLS); anything outward
                  comes back as kind=confirm and waits for /confirm.
POST /confirm {"id": "...", "session": optional} -> same shape; runs the held task with full permissions. 404 if unknown/expired/used.
POST /cancel  {"id": "..."} -> {"ok": true, "cancelled": bool}
GET  /history last 100 iphone rows, each with kind/options/action (action.live = still confirmable)
GET  /stats   counts for today / all time
GET  /boards  [{name, mtime}] newest first: ~/Notes/boards/*.html plus "playroom" (the iPad Boards tab)
GET  /boards/<name>  that board's HTML (drawings come back through /ask with images)
GET  /components     [{name, mtime}] all .html files under ~/Projects/playroom/components (relative paths)
GET  /components/<name>     raw HTML of that component (header X-Mtime)
PUT  /components/<name>     write raw HTML body -> {"ok": true, "name": ..., "mtime": ...}
DELETE /components/<name>   remove that component -> {"ok": true, "deleted": true}
GET  /open/<name>  302 to brain://board/<name> (no token: it's a tappable link you can text yourself, says nothing)
GET  /file/<name>  a file from ~/Notes/attach (no token: links on calendar events; tailnet only, one flat folder)
GET  /drill  list of study drills in ~/Notes/drills (no token: for a saved Safari link on an iPad; tailnet only)
GET  /drill/<name>  that drill's HTML
POST /drill/<name>  {"answers": {...}} -> saved to ~/Notes/drills/<name>.answers.json for Claude to mark
GET  /b, /b/<name>  boards from ~/Notes/boards in plain Safari (the iPad has no Brain app), with a Pencil layer + Send added
POST /b/<name>  {"answers": {...}, "ink": "data:image/png;base64,..."} -> boards/<name>.answers.json + <name>.ink.png
GET  /health
All other routes need  Authorization: Bearer <token>  (token in ~/.config/scout/claude-token).
`python3 listener.py --test` runs the self-check (fake Claude, real HTTP + SQLite).
"""
import base64, hmac, json, mimetypes, os, re, shlex, sqlite3, subprocess, sys, threading, time, uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote



def tailscale_ip():
    """This Mac's Tailscale address. Never falls back to 0.0.0.0: without Tailscale, Scout doesn't start."""
    for exe in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            ip = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=10).stdout.split()
            if ip and re.fullmatch(r"100(\.\d{1,3}){3}", ip[0]):
                return ip[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
    sys.exit("Scout: Tailscale isn't running. Start it, or set SCOUT_HOST.")


NAME = os.environ.get("SCOUT_NAME") or (subprocess.run(["id", "-F"], capture_output=True, text=True).stdout.split() or ["the owner"])[0]
NOTES = Path(os.environ.get("SCOUT_NOTES", "~/Notes")).expanduser()  # the folder Claude reads and may edit
HOST = os.environ.get("SCOUT_HOST")  # unset = this Mac's Tailscale address, found when it starts
PORT = int(os.environ.get("SCOUT_LISTENER_PORT", "8090"))
MODEL = os.environ.get("SCOUT_MODEL", "sonnet")
CLAUDE = os.path.expanduser("~/.local/bin/claude")
BACKUP = shlex.split(os.environ.get("SCOUT_BACKUP", ""))  # optional, used when Claude is at its limit
LIMIT_RE = re.compile(r"hit your|usage limit|rate limit|overloaded|resets \d", re.I)
CWD = str(NOTES)
ATTACH = NOTES / "attach"
DRILLS = NOTES / "drills"
DB = Path(os.environ.get("SCOUT_DB", "~/.local/share/claude-log/chats.db")).expanduser()
TOKEN_FILE = Path("~/.config/scout/claude-token").expanduser()
TIMEOUT = 240
UPLOADS = Path("~/.local/state/scout-uploads").expanduser()
MAX_BODY = 12_000_000  # a few phone photos, resized by the app
PENDING_FILE = Path(os.environ.get("SCOUT_PENDING", "~/.local/state/scout/pending.json")).expanduser()
PENDING_TTL = 30 * 60
RETRY_TTL = 4 * 3600  # keep a rate-limited confirm alive until Claude's limit resets
UPLOAD_TTL = 7 * 86400
BOARDS = NOTES / "boards"
RULES_FILE = Path(os.environ.get("SCOUT_RULES", "~/.config/scout/rules.md")).expanduser()  # your own extra instructions, if you want any

# Added to boards served at /b/<name>: the Pencil draws over the page (fingers still scroll and tap), with a pencil set
# (pink/blue/black/highlighter, stroke eraser, Undo, Clear),
# answer boxes are any element with data-answer="a" (same as the Mac whiteboard), Send posts both back.
BOARD_INK = b"""<script>(() => {
  const cv = document.createElement('canvas'), d = devicePixelRatio, de = document.documentElement;
  const W = Math.max(de.scrollWidth, innerWidth), H = Math.max(de.scrollHeight, innerHeight);
  cv.width = W * d; cv.height = H * d;
  cv.style.cssText = `position:absolute;left:0;top:0;width:${W}px;height:${H}px;pointer-events:none;z-index:2147483645;mix-blend-mode:multiply`;  // multiply: the highlighter shows the text under it
  document.body.append(cv);
  const g = cv.getContext('2d'); g.scale(d, d); g.lineCap = g.lineJoin = 'round';
  // the pencil set: strokes are kept as points so Undo and the stroke eraser can redraw
  let strokes = [], done = [], cur = null, color = '#ff4fb6', erasing = false;
  const draw = (s) => { g.strokeStyle = s.c; g.lineWidth = s.w; g.beginPath(); s.p.forEach(([x, y], i) => i ? g.lineTo(x, y) : g.moveTo(x, y)); if (s.p.length === 1) g.lineTo(s.p[0][0] + 0.1, s.p[0][1]); g.stroke(); };
  const redraw = () => { g.clearRect(0, 0, W, H); strokes.forEach(draw); };
  const eraseAt = (x, y) => { const hit = strokes.filter((s) => s.p.some(([a, b]) => (a - x) ** 2 + (b - y) ** 2 < 196));
    if (hit.length) { strokes = strokes.filter((s) => !hit.includes(s)); done.push({ erased: hit }); redraw(); } };
  const field = (t) => t.closest?.('input,textarea,button,select,a,[contenteditable],#wb-tools');
  let lastPen = 0;  // palm rejection: right after the Pencil was used, a finger/palm touch can't focus a text box or tap a button
  document.addEventListener('touchstart', (e) => { const t = e.touches[0];
    if (t?.touchType === 'stylus') { lastPen = Date.now(); if (!field(e.target)) e.preventDefault(); }
    else if ((cur || Date.now() - lastPen < 1500) && field(e.target) && !e.target.closest('#wb-tools')) e.preventDefault(); }, { passive: false });
  document.addEventListener('touchmove', (e) => { if (cur) e.preventDefault(); }, { passive: false });
  document.addEventListener('pointerdown', (e) => { if (e.pointerType !== 'pen' || field(e.target)) return;
    cur = erasing ? 'erase' : { c: color, w: color === '#fff59d' ? 16 : 3, p: [[e.pageX, e.pageY]] };
    if (cur === 'erase') eraseAt(e.pageX, e.pageY); else { strokes.push(cur); done.push({ added: cur }); draw(cur); } });
  document.addEventListener('pointermove', (e) => { if (!cur || e.pointerType !== 'pen') return;
    for (const c of (e.getCoalescedEvents ? e.getCoalescedEvents() : [e])) {
      if (cur === 'erase') eraseAt(c.pageX, c.pageY); else cur.p.push([c.pageX, c.pageY]); }
    if (cur !== 'erase') redraw(); });
  addEventListener('pointerup', (e) => { if (e.pointerType === 'pen') lastPen = Date.now(); cur = null; });
  const undo = () => { const a = done.pop(); if (!a) return; if (a.added) strokes = strokes.filter((s) => s !== a.added); else strokes.push(...a.erased); redraw(); };
  const bar = Object.assign(document.createElement('div'), { id: 'wb-tools' });
  bar.style.cssText = 'position:fixed;left:16px;bottom:16px;z-index:2147483646;display:flex;gap:6px;align-items:center;background:#fff;border:2px solid #17171c;border-radius:999px;padding:6px 10px;font:600 16px system-ui';
  const btn = (label, fn, extra = '') => { const b = Object.assign(document.createElement('button'), { innerHTML: label, onclick: fn });
    b.style.cssText = 'border:0;background:none;font:inherit;color:#17171c;min-width:40px;height:40px;border-radius:999px;cursor:pointer;' + extra; bar.append(b); return b; };
  const pick = (b) => { bar.querySelectorAll('[data-tool]').forEach((x) => { x.style.outline = x === b ? '3px solid #17171c' : 'none'; }); };
  for (const [c, name] of [['#ff4fb6', 'pink'], ['#3a35ff', 'blue'], ['#17171c', 'black'], ['#fff59d', 'highlight']]) {
    const b = btn('', () => { color = c; erasing = false; pick(b); }, `background:${c};width:28px;min-width:28px;height:28px;margin:0 3px;border:1px solid #77767f`);
    b.dataset.tool = name; b.ariaLabel = name; if (c === color) pick(b); }
  const er = btn('Eraser', () => { erasing = true; pick(er); }); er.dataset.tool = 'eraser';
  btn('Undo', undo);
  btn('Clear', () => { if (!strokes.length) return; done.push({ erased: strokes }); strokes = []; redraw(); });
  document.body.append(bar);
  document.body.append(Object.assign(document.createElement('div'), { style: 'height:96px' }));  // room so the toolbar and Send never sit on the last text
  const send = Object.assign(document.createElement('button'), { textContent: 'Send \\u2713' });
  send.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483646;font:600 18px system-ui;color:#fff;background:#17171c;border:0;border-radius:12px;padding:12px 20px';
  send.onclick = () => {
    const answers = {}; document.querySelectorAll('[data-answer]').forEach((el) => { answers[el.dataset.answer] = el.value ?? el.textContent; });
    send.textContent = 'Sending\\u2026';
    fetch(location.pathname, { method: 'POST', body: JSON.stringify({ answers, ink: cv.toDataURL() }) })
      .then((r) => r.json()).then((j) => { send.textContent = j.ok ? 'Sent \\u2713' : 'Failed, try again'; })
      .catch(() => { send.textContent = 'Failed, try again'; });
  };
  document.body.append(send);
})();</script>"""
PLAYROOM = Path("~/Projects/playroom/index.html").expanduser()
COMPONENTS = Path(os.environ.get("SCOUT_COMPONENTS", "~/Projects/playroom/components")).expanduser()
# Phone run: dontAsk denies every tool not listed here. Bash is denied outright because the user sandbox
# auto-approves sandboxed Bash even in dontAsk (tested 2026-12-02). Outward actions go through /confirm.
PHONE_TOOLS = ["Read", "Grep", "Glob", "WebSearch", "WebFetch", f"Edit(/{NOTES}/**)", f"Write(/{NOTES}/**)",
               *("mcp__claude_ai_Gmail__" + t for t in ("search_threads", "get_thread", "get_message", "list_labels", "list_drafts", "get_draft")),
               *("mcp__claude_ai_Google_Calendar__" + t for t in ("list_events", "get_event", "search_events", "suggest_time", "list_calendars")),
               *os.environ.get("SCOUT_TOOLS", "").split()]  # extra tools you allow, by name
PHONE_FLAGS = ["--permission-mode", "dontAsk", "--disallowedTools", "Bash", "--allowedTools", *PHONE_TOOLS]
VOICE = (f"This question came from {NAME}'s phone and the answer is read aloud. Answer in 1-3 short "
         "plain spoken sentences: no markdown, lists, URLs or emoji. Check the notes in this folder before guessing.")
TEXT = f"This question came from {NAME}'s phone app. Keep it short; light markdown is fine."
SCOUT_RULES = """
You are answering on OWNER's phone. In this run you can only read (files, web, Gmail and Calendar search/read) and edit files inside NOTES. You cannot send email or messages, run commands, git push, edit anything outside NOTES, create/change calendar events, buy anything, or do anything outward or hard to undo. If the request needs any of that, do NOT attempt it: gather what you need by reading, then describe it for OWNER to confirm.
In the SCOUT line, add "via":[...] naming every model that produced this answer, yourself included, as short names, e.g. "via":["sonnet","hydrogen"].
END every reply with exactly one final line, nothing after it, one of:
SCOUT {"kind":"answer"}   -- a plain answer, or the task is done.
SCOUT {"kind":"question","options":["...","..."]}   -- you need input from OWNER; options = 2-4 short tap-able replies, or [] for free text.
SCOUT {"kind":"confirm","summary":"Forward the club email to Sam","task":"<full self-contained instruction, with ids/addresses/text, that a later run with full permissions can execute without this conversation>"}   -- the request needs something this run can't do. The reply above it says briefly what you will do once they tap Confirm.""".replace("OWNER", NAME).replace("NOTES", str(NOTES))
if RULES_FILE.exists():
    SCOUT_RULES = RULES_FILE.read_text(encoding="utf-8") + "\n" + SCOUT_RULES  # yours first, so the last line stays the SCOUT line
CONFIRMED = (f"{NAME} already confirmed this on their phone. Report the result in 1-2 plain sentences, no markdown. "
             'End with the line SCOUT {"kind":"answer"} (or SCOUT {"kind":"question","options":[...]} if you truly need input).')


def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=15.0)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=15000")
    c.execute("""CREATE TABLE IF NOT EXISTS ledger (
        id INTEGER PRIMARY KEY, ts TEXT NOT NULL, source TEXT NOT NULL, mode TEXT,
        q TEXT, answer TEXT, session_id TEXT, ms INTEGER, ok INTEGER,
        model TEXT, cost_usd REAL, error TEXT)""")
    if "extra" not in {r[1] for r in c.execute("PRAGMA table_info(ledger)")}:
        try:  # nullable JSON {kind, options, action} for Scout rows; other tools ignore it
            c.execute("ALTER TABLE ledger ADD COLUMN extra TEXT")
        except sqlite3.OperationalError:  # another process added it first
            pass
    return c


def log(**row):
    row.setdefault("ts", datetime.now().astimezone().isoformat(timespec="seconds"))
    with db() as c:
        c.execute(f"INSERT INTO ledger ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def phone_cmd(q, mode="voice", session_id=None):
    """mode voice|text = restricted phone run; mode confirmed = full permissions (settings defaultMode)."""
    if mode == "confirmed":
        # Fresh session: never --resume a phone conversation that may contain untrusted email/photo/note content.
        return [CLAUDE, "-p", q, "--output-format", "json", "--model", MODEL, "--append-system-prompt", CONFIRMED]
    cmd = [CLAUDE, "-p", q, "--output-format", "json", "--model", MODEL,
           "--append-system-prompt", (VOICE if mode == "voice" else TEXT) + "\n" + SCOUT_RULES, *PHONE_FLAGS]
    return cmd + (["--resume", session_id] if session_id else [])


def ask_backup(q, mode="voice"):
    """Runs SCOUT_BACKUP (any command that reads a prompt on stdin and prints an answer) when Claude hits its usage limit."""
    t = time.monotonic()
    full = ((VOICE if mode == "voice" else TEXT) + "\n" + SCOUT_RULES +
            "\nYou are the backup while Claude is at its limit. You may have no tools: for anything outward, emit a confirm card."
            f"\n\n--- {NAME}'s request ---\n{q}")
    try:
        p = subprocess.run(BACKUP, cwd=CWD, input=full, capture_output=True, text=True, timeout=TIMEOUT)
        err = None if p.returncode == 0 else (p.stderr or p.stdout)[-500:] or f"backup exit {p.returncode}"
        answer = (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        answer, err = "", f"backup failed: {e}"
    return {"answer": "" if err else answer, "error": err, "session_id": None,
            "ms": int((time.monotonic() - t) * 1000), "ok": int(not err and bool(answer)),
            "model": Path(BACKUP[0]).name, "cost_usd": None}


def notes_for(q):
    """Likely notes for this question from `brain find` (local, by meaning + memory). '' if unavailable."""
    try:
        p = subprocess.run(["python3", str(Path(CWD) / ".brain" / "find.py"), "--json", q[:500]],
                           capture_output=True, text=True, timeout=4)
        hits = json.loads(p.stdout or "[]")[:3]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    return ("\n\n(brain find: notes that may answer this, check before trusting: "
            + " | ".join(f"{h['path']} ({h['title']})" for h in hits) + ")") if hits else ""


def ask(q, mode="voice", session_id=None):
    if mode != "confirmed":
        q += notes_for(q)
    cmd = phone_cmd(q, mode, session_id)
    t = time.monotonic()
    p = None
    try:
        p = subprocess.run(cmd, cwd=CWD, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL,
                           env={**os.environ, "BRAIN_FIND_NOHOOK": "1"})  # notes already added above
        out = json.loads(p.stdout or "{}")
        err = None if (p.returncode == 0 and not out.get("is_error")) else (
            out.get("result") or p.stderr[-500:] or f"exit {p.returncode}")
    except subprocess.TimeoutExpired:
        out, err = {}, "Claude timed out"
    except json.JSONDecodeError:
        out, err = {}, (p.stderr or p.stdout)[-500:]
    except OSError as e:  # claude missing / not executable
        out, err = {}, f"could not start Claude: {e}"
    if BACKUP and err and mode != "confirmed" and LIMIT_RE.search(err):
        fb = ask_backup(q, mode)
        if fb["ok"]:
            return fb
    answer = (out.get("result") or "").strip()
    return {"answer": "" if err else answer, "error": err, "session_id": out.get("session_id") or session_id,
            "ms": int((time.monotonic() - t) * 1000), "ok": int(not err and bool(answer)),
            "model": ",".join(out.get("modelUsage", {})) or MODEL, "cost_usd": out.get("total_cost_usd")}


SCOUT_LINE = re.compile(r"^[ \t`]*SCOUT[ \t]*(.*?)[ \t`]*$", re.M)


def parse_via(answer):
    """Models the SCOUT line says produced the answer, e.g. ["sonnet", "hydrogen"]. [] if absent."""
    try:
        v = json.loads(SCOUT_LINE.findall(answer or "")[-1]).get("via")
    except (IndexError, ValueError, AttributeError):
        return []
    return [str(m).strip().lower()[:20] for m in v if str(m).strip()][:6] if isinstance(v, list) else []


def parse_kind(answer):
    """Strip the trailing SCOUT {...} line. -> (answer, kind, options, summary, task). Missing/malformed = answer."""
    lines = SCOUT_LINE.findall(answer or "")
    text = SCOUT_LINE.sub("", answer or "").strip()
    try:
        meta = json.loads(lines[-1]) if lines else {}
        meta = meta if isinstance(meta, dict) else {}
    except ValueError:
        meta = {}
    kind = meta.get("kind")
    options = [str(o)[:60] for o in meta.get("options") or [] if str(o).strip()][:4] if isinstance(meta.get("options"), list) else []
    task, summary = str(meta.get("task") or "").strip(), str(meta.get("summary") or "").strip()
    if kind == "confirm" and task:
        return text, "confirm", options, (summary or task)[:120], task
    return text, "question" if kind == "question" else "answer", options if kind == "question" else [], "", ""


class Pending:
    """Confirm-able actions, id -> {summary, task, session, exp}. Persisted so a restart keeps them. Single use."""
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        try:
            self.items = json.loads(path.read_text())
        except (OSError, ValueError):
            self.items = {}

    def _save(self):
        now = time.time()
        self.items = {k: v for k, v in self.items.items() if v["exp"] > now}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def add(self, summary, task, session):
        aid = uuid.uuid4().hex
        with self.lock:
            self.items[aid] = {"summary": summary, "task": task, "session": session, "exp": time.time() + PENDING_TTL}
            self._save()
        return aid

    def live(self, aid):
        with self.lock:
            v = self.items.get(str(aid))
            return bool(v and v["exp"] > time.time())

    def pop(self, aid):
        with self.lock:
            v = self.items.pop(str(aid), None)
            self._save()
        return v if v and v["exp"] > time.time() else None

    def restore(self, aid, act):
        with self.lock:
            self.items[str(aid)] = {**act, "exp": max(act["exp"], time.time() + RETRY_TTL)}
            self._save()


def prune_uploads():
    cutoff = time.time() - UPLOAD_TTL
    for f in UPLOADS.glob("*") if UPLOADS.exists() else []:
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def save_images(images):
    """base64 JPEGs from the app -> files Claude can Read. Raises ValueError on anything that isn't a JPEG/PNG."""
    import base64
    out = []
    for i, b64 in enumerate(images[:4]):
        data = base64.b64decode(str(b64), validate=True)
        ext = ".jpg" if data[:3] == b"\xff\xd8\xff" else ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else None
        if not ext:
            raise ValueError("image %d is not a JPEG or PNG" % i)
        UPLOADS.mkdir(parents=True, exist_ok=True)
        p = UPLOADS / f"{datetime.now():%Y%m%d}-{uuid.uuid4().hex}{ext}"
        p.write_bytes(data)
        out.append(p)
    if out:
        prune_uploads()
    return out


def component_path(raw_name):
    """Resolve a component relative path strictly inside COMPONENTS, requiring .html and no hidden/traversal parts."""
    rel = unquote(raw_name.split("?", 1)[0])
    if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        return None, None
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None, None
    if not parts[-1].lower().endswith(".html"):
        return None, None
    root = COMPONENTS.resolve()
    target = (root / Path(*parts)).resolve()
    if target == root or os.path.commonpath([str(root), str(target)]) != str(root):
        return None, None
    return target, "/".join(parts)


def component_files():
    """Return sorted [{name, mtime}] for every .html file inside COMPONENTS (skipping hidden files/dirs)."""
    if not COMPONENTS.exists():
        return []
    root = COMPONENTS.resolve()
    out = []
    for p in sorted(root.rglob("*.html")):
        if not p.is_file():
            continue
        try:
            rel_parts = p.relative_to(root).parts
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel_parts):
            continue
        resolved = p.resolve()
        if os.path.commonpath([str(root), str(resolved)]) != str(root):
            continue
        out.append({"name": "/".join(rel_parts), "mtime": round(p.stat().st_mtime, 3)})
    return out


def board_files():
    """name -> path. Names are bare stems, so a request can never point outside BOARDS."""
    out = {f.stem: f for f in BOARDS.glob("*.html")} if BOARDS.exists() else {}
    if PLAYROOM.exists():
        out["playroom"] = PLAYROOM
    return out


def playroom_shelves():
    """Playroom's shelves live in files on the Mac; the iPad can't pick them, so they ride along with the page.
    Each is imported once: a shelf whose section titles are all already there is skipped."""
    shelves = {f.name.split(".")[0]: json.loads(f.read_text()) for f in sorted(PLAYROOM.parent.glob("shelves/*.playroom.json"))}
    data = json.dumps(shelves).replace("</", "<\\/")
    return ("<script>for (const [n, d] of Object.entries(%s)) if (Array.isArray(d.sections) && d.sections.length && "
            "!d.sections.every(s => SHELF.some(x => x.title === String(s.title || d.name || n).slice(0, 60)))) importShelf(d, n)</script>"
            % data).encode()


def history(n=100, pending=None):
    """Last n iPhone exchanges, oldest first, so the app can recover anything it missed (incl. confirms/questions)."""
    with db() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("SELECT ts, mode, q, answer, session_id, ms, ok, error, extra FROM ledger "
                         "WHERE source='iphone' ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    chats = []
    for r in reversed(rows):
        d = dict(r)
        try:
            x = json.loads(d.pop("extra") or "{}")
        except ValueError:
            x = {}
        action = x.get("action")
        if action:
            action["live"] = bool(pending and pending.live(action["id"]))
        chats.append({**d, "kind": x.get("kind", "answer"), "options": x.get("options", []), "action": action, "via": x.get("via", [])})
    return {"chats": chats}


def stats():
    with db() as c:
        one = lambda sql: c.execute(sql).fetchone()
        today = one("SELECT count(*), avg(ok), avg(ms) FROM ledger WHERE date(ts)=date('now','localtime')")
        total = one("SELECT count(*), avg(ok), sum(cost_usd) FROM ledger")
        by_src = dict(c.execute("SELECT source, count(*) FROM ledger GROUP BY source").fetchall())
    return {"today": {"n": today[0], "ok_rate": today[1], "avg_ms": today[2]},
            "all": {"n": total[0], "ok_rate": total[1], "cost_usd": total[2]}, "by_source": by_src}


class H(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):  # phone hung up; the ledger row is already written
            self.close_connection = True
            sys.stderr.write(f"{datetime.now():%H:%M:%S} {self.client_address[0]} hung up before {self.path} reply\n")

    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        if n > MAX_BODY:
            while n > 0:  # drain so the client gets the 400 instead of a reset
                chunk = self.rfile.read(min(n, 1 << 16))
                if not chunk:
                    break
                n -= len(chunk)
            raise ValueError("too big")
        req = json.loads(self.rfile.read(n))
        if not isinstance(req, dict):
            raise TypeError("expected a JSON object")
        return req

    def run(self, prompt, mode, sid):
        """server.ask + SCOUT parsing. Never raises: a crash becomes an error reply, not a hung phone."""
        try:
            r = self.server.ask(prompt, mode, sid)
        except Exception as e:
            r = {"answer": "", "error": f"listener error: {e}", "session_id": sid, "ms": 0, "ok": 0, "model": MODEL, "cost_usd": None}
        via = parse_via(r.get("answer"))
        answer, kind, options, summary, task = parse_kind(r.get("answer"))
        action = None
        if kind == "confirm":
            action = {"id": self.server.pending.add(summary, task, r.get("session_id")), "summary": summary, "task": task}
        return {**r, "answer": answer, "kind": kind, "options": options, "action": action, "via": via,
                "ok": int(bool(r.get("ok")) and bool(answer or action))}

    def finish_turn(self, source, mode, q, r):
        extra = json.dumps({"kind": r["kind"], "options": r["options"], "action": r["action"], "via": r.get("via", [])})
        log(source=source, mode=mode, q=q, answer=r["answer"], session_id=r["session_id"], ms=r["ms"],
            ok=r["ok"], model=r["model"], cost_usd=r["cost_usd"], error=r["error"], extra=extra)
        self.reply(200 if r["ok"] else 502, r)

    def authed(self):
        got = self.headers.get("Authorization", "")
        if hmac.compare_digest(got.encode(), f"Bearer {self.server.token}".encode()):
            return True
        self.reply(401, {"error": "unauthorized"})
        return False

    def drill(self):
        """GET/POST /drill[/<name>] (study drills) and /b[/<name>] (boards in plain Safari, Pencil ink + Send added).
        Returns True if it handled the request."""
        prefix = next((p for p in ("/drill", "/b") if self.path.split("?")[0] == p or self.path.startswith(p + "/")), None)
        if not prefix:
            return False
        folder = DRILLS if prefix == "/drill" else BOARDS
        name = self.path[len(prefix) + 1:].split("?")[0]
        if not name and self.command == "GET":
            rows = sorted(folder.glob("*.html"), key=lambda f: -f.stat().st_mtime)
            links = "".join(f'<a href="{prefix}/{f.stem}">{f.stem.replace("-", " ")}</a>' for f in rows)
            body = (f'<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>Drills</title>'
                    f'<style>body{{font:20px system-ui;margin:32px;color:#17171c}}a{{display:block;padding:16px;margin:10px 0;'
                    f'border:2px solid #17171c;border-radius:12px;color:inherit;text-decoration:none}}</style>'
                    f'<h1>{"Drills" if prefix == "/drill" else "Boards"}</h1>{links or "<p>None yet.</p>"}').encode()
            ctype = "text/html; charset=utf-8"
        else:
            f = folder / f"{name}.html"
            if not re.fullmatch(r"[a-z0-9_-]+", name) or not f.is_file():
                self.reply(404, {"error": "no such drill"})
                return True
            if self.command == "POST":
                try:
                    req = self.body()
                    ans = req["answers"]
                except (ValueError, KeyError, TypeError) as e:
                    self.reply(400, {"error": f"bad request: {e}"})
                    return True
                out = {"saved": datetime.now().isoformat(timespec="seconds"), "answers": ans}
                ink = req.get("ink")
                if isinstance(ink, str) and ink.startswith("data:image/png;base64,"):  # Pencil layer -> a PNG Claude can Read
                    (folder / f"{name}.ink.png").write_bytes(base64.b64decode(ink.split(",", 1)[1]))
                    out["ink"] = str(folder / f"{name}.ink.png")
                (folder / f"{name}.answers.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
                self.reply(200, {"ok": True, "saved": out["saved"]})
                return True
            body, ctype = f.read_bytes() + (BOARD_INK if prefix == "/b" else b""), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def do_GET(self):
        if self.drill():
            return
        if self.path.startswith("/open/") and re.fullmatch(r"[A-Za-z0-9_-]+", self.path[6:]):
            self.send_response(302)
            self.send_header("Location", "brain://board/" + self.path[6:])
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if self.path.startswith("/file/"):
            name = unquote(self.path[6:].split("?")[0])
            f = ATTACH / name
            if not re.fullmatch(r"[^/\\.][^/\\]*", name) or not f.is_file():
                return self.reply(404, {"error": "no such file"})
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
            self.send_header("Content-Disposition", "inline")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if not self.authed():
            return
        if self.path == "/health":
            return self.reply(200, {"ok": True})
        if self.path == "/history":
            return self.reply(200, history(pending=self.server.pending))
        if self.path == "/stats":
            return self.reply(200, stats())
        if self.path == "/components" or self.path.startswith("/components?"):
            return self.reply(200, component_files())
        if self.path.startswith("/components/"):
            p, rel = component_path(self.path[12:])
            if not p:
                return self.reply(400, {"error": "invalid component name"})
            if not p.is_file():
                return self.reply(404, {"error": "no such component"})
            body = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Mtime", str(round(p.stat().st_mtime, 3)))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if self.path == "/boards":
            b = [{"name": k, "mtime": int(v.stat().st_mtime)} for k, v in board_files().items()]
            return self.reply(200, sorted(b, key=lambda x: -x["mtime"]))
        if self.path.startswith("/boards/"):
            f = board_files().get(self.path[8:])
            if not f:
                return self.reply(404, {"error": "no such board"})
            body = f.read_bytes() + (playroom_shelves() if f == PLAYROOM else b"")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        self.reply(404, {"error": "not found"})

    def raw_body(self):
        n = int(self.headers.get("Content-Length", 0))
        if n > MAX_BODY:
            while n > 0:
                chunk = self.rfile.read(min(n, 1 << 16))
                if not chunk:
                    break
                n -= len(chunk)
            raise ValueError("too big")
        return self.rfile.read(n)

    def do_PUT(self):
        if not self.authed():
            return
        if not self.path.startswith("/components/"):
            return self.reply(404, {"error": "not found"})
        p, rel = component_path(self.path[12:])
        if not p:
            return self.reply(400, {"error": "invalid component name"})
        try:
            data = self.raw_body()
        except ValueError as e:
            return self.reply(400, {"error": f"bad request: {e}"})
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".html.tmp." + uuid.uuid4().hex[:8])
        tmp.write_bytes(data)
        tmp.replace(p)
        return self.reply(200, {"ok": True, "name": rel, "mtime": round(p.stat().st_mtime, 3)})

    def do_DELETE(self):
        if not self.authed():
            return
        if not self.path.startswith("/components/"):
            return self.reply(404, {"error": "not found"})
        p, rel = component_path(self.path[12:])
        if not p:
            return self.reply(400, {"error": "invalid component name"})
        if not p.is_file():
            return self.reply(404, {"error": "no such component"})
        # Never a hard delete: keep it in ~/Projects/playroom/.components-trash
        trash = COMPONENTS.parent / ".components-trash"; trash.mkdir(exist_ok=True)
        p.replace(trash / f"{uuid.uuid4().hex[:6]}-{p.name}")
        return self.reply(200, {"ok": True, "deleted": True, "name": rel})

    def do_POST(self):
        if self.drill():
            return
        if not self.authed():
            return
        if self.path not in ("/ask", "/confirm", "/cancel"):
            return self.reply(404, {"error": "not found"})
        try:
            req = self.body()
            if self.path == "/ask":
                q = str(req["q"]).strip()
                paths = save_images(req.get("images") or [])
                if not q and not paths:
                    raise ValueError("empty q")
            else:
                aid = str(req["id"])
        except (ValueError, KeyError, TypeError) as e:  # JSONDecodeError is a ValueError
            return self.reply(400, {"error": f"bad request: {e}"})
        if self.path == "/cancel":
            return self.reply(200, {"ok": True, "cancelled": self.server.pending.pop(aid) is not None})
        if self.path == "/confirm":
            act = self.server.pending.pop(aid)
            if not act:
                return self.reply(404, {"error": "unknown or expired action"})
            r = self.run(f"{NAME} confirmed this on their phone. Do exactly this and report the result briefly: " + act["task"],
                         "confirmed", None)
            err = r.get("error") or ""
            if not r["ok"] and (LIMIT_RE.search(err) or "could not start" in err.lower()):
                self.server.pending.restore(aid, act)
                r["retryable"] = True
            return self.finish_turn("iphone", "confirmed", "\u2705 " + act["summary"], r)
        source = str(req.get("source", "unknown"))[:32]
        mode = "text" if req.get("mode") == "text" else "voice"
        prompt = q or "What's in this photo?"
        if paths:
            prompt += "\n\n%s attached %d photo(s) from their phone. Read them first: %s" % (NAME, len(paths), ", ".join(map(str, paths)))
            q = (q + " " if q else "") + "\U0001f4f7" * len(paths)  # what the chat shows
        self.finish_turn(source, mode, q, self.run(prompt, mode, req.get("session_id") or None))

    def log_message(self, fmt, *a):
        sys.stderr.write(f"{datetime.now():%H:%M:%S} {self.address_string()} {fmt % a}\n")


def serve(host, port=PORT, token=None, ask_fn=ask):
    s = ThreadingHTTPServer((host, port), H)
    s.token = token or TOKEN_FILE.read_text().strip()
    s.ask = ask_fn
    s.pending = Pending(PENDING_FILE)
    prune_uploads()
    return s


def selftest():
    import tempfile, threading, urllib.error, urllib.request
    global DB, PENDING_FILE
    tmp = Path(tempfile.mkdtemp())
    DB, PENDING_FILE = tmp / "t.db", tmp / "pending.json"

    # kind parsing: answer / question / confirm / missing / malformed / confirm without task
    assert parse_kind('Hi.\nSCOUT {"kind":"answer"}') == ("Hi.", "answer", [], "", "")
    assert parse_kind('Which?\nSCOUT {"kind":"question","options":["A","B"]}') == ("Which?", "question", ["A", "B"], "", "")
    assert parse_kind('Will do.\n`SCOUT {"kind":"confirm","summary":"Email F","task":"send hi to f@x"}`\n') == \
        ("Will do.", "confirm", [], "Email F", "send hi to f@x")
    assert parse_kind("No line") == ("No line", "answer", [], "", "")
    assert parse_via('x\nSCOUT {"kind":"answer","via":["Sonnet","hydrogen"]}') == ["sonnet", "hydrogen"]
    assert parse_via("x") == [] and parse_via('x\nSCOUT {"kind":"answer","via":"neon"}') == []
    assert parse_kind('x\nSCOUT {"kind":"answer","via":["neon"]}') == ("x", "answer", [], "", "")
    assert parse_kind("Hm\nSCOUT {kind: oops") == ("Hm", "answer", [], "", "")
    assert parse_kind('x\nSCOUT {"kind":"confirm","summary":"s"}')[1] == "answer"  # nothing to run
    assert parse_kind('x\nSCOUT ["kind"]')[1] == "answer" and parse_kind(None)[0] == ""

    # restricted phone cmd vs full confirmed cmd
    c = phone_cmd("q", "text", "sid")
    assert c[c.index("--permission-mode") + 1] == "dontAsk" and c[c.index("--disallowedTools") + 1] == "Bash", c
    assert "Read" in c and "mcp__claude_ai_Gmail__search_threads" in c and "mcp__claude_ai_Gmail__send_message" not in c
    assert f"Edit(/{NOTES}/**)" in c and "SCOUT {" in c[c.index("--append-system-prompt") + 1] and c[-2:] == ["--resume", "sid"]
    c = phone_cmd("q", "confirmed", "sid")
    assert "--permission-mode" not in c and "--allowedTools" not in c and "--resume" not in c, c

    # pending: single use, expiry, persisted across restart
    pd = Pending(PENDING_FILE)
    a = pd.add("sum", "task", "s1")
    assert Pending(PENDING_FILE).live(a)  # a new listener sees it
    assert pd.pop(a)["task"] == "task" and pd.pop(a) is None
    b = pd.add("sum", "task", None)
    pd.items[b]["exp"] = time.time() - 1
    assert not pd.live(b) and pd.pop(b) is None

    # ask() survives claude not being startable
    global CLAUDE
    CLAUDE, real = "/nonexistent/claude", CLAUDE
    r = ask("hi", "text")
    assert r["error"].startswith("could not start Claude") and r["ok"] == 0, r
    CLAUDE = real

    def fake(q, mode, sid):
        if "email" in q and mode != "confirmed":
            a = 'I will email F.\nSCOUT {"kind":"confirm","summary":"Email F hi","task":"Send F an email saying hi"}'
        elif "which" in q:
            a = 'Which one?\nSCOUT {"kind":"question","options":["A","B"]}'
        elif "crash" in q:
            raise RuntimeError("boom")
        else:
            a = f"echo {q}" + ("" if mode != "confirmed" else '\nSCOUT {"kind":"answer"}')
        return {"answer": a, "error": None, "session_id": sid or "s1", "ms": 5, "ok": 1, "model": "fake", "cost_usd": 0.01}
    s = serve("127.0.0.1", 0, "tok", fake)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{s.server_port}"

    def call(path, body=None, tok="tok"):
        r = urllib.request.Request(url + path, data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Authorization": f"Bearer {tok}"})
        try:
            with urllib.request.urlopen(r) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    assert call("/health", tok="nope")[0] == 401
    global BOARDS
    BOARDS = tmp / "boards"
    BOARDS.mkdir()
    (BOARDS / "algo.html").write_text("<h1>hi</h1>")
    assert "algo" in [b["name"] for b in call("/boards")[1]]
    r = urllib.request.Request(url + "/boards/algo", headers={"Authorization": "Bearer tok"})
    assert urllib.request.urlopen(r).read() == b"<h1>hi</h1>"
    r = urllib.request.Request(url + "/open/algo")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a): return None
    try:
        urllib.request.build_opener(NoRedirect).open(r)
    except urllib.error.HTTPError as e:
        assert e.code == 302 and e.headers["Location"] == "brain://board/algo"
    assert call("/open/a%22b", tok="")[0] == 401
    global ATTACH
    ATTACH = tmp / "attach"; ATTACH.mkdir(); (ATTACH / "lab 2.pdf").write_bytes(b"%PDF")
    (tmp / "secret.txt").write_text("no")
    with urllib.request.urlopen(url + "/file/lab%202.pdf") as res:
        assert res.read() == b"%PDF" and res.headers["Content-Type"] == "application/pdf"
    for bad in ("..%2Fsecret.txt", "%2E%2E%2Fsecret.txt", ".hidden", "nope.pdf"):
        assert call("/file/" + bad, tok="")[0] == 404, bad
    global PLAYROOM
    PLAYROOM = tmp / "pr" / "index.html"
    (tmp / "pr" / "shelves").mkdir(parents=True)
    PLAYROOM.write_text("<p>pr</p>")
    (tmp / "pr" / "shelves" / "a.playroom.json").write_text('{"sections":[{"title":"A</script>","items":[]}]}')
    r = urllib.request.Request(url + "/boards/playroom", headers={"Authorization": "Bearer tok"})
    page = urllib.request.urlopen(r).read().decode()
    assert page.startswith("<p>pr</p><script>") and "importShelf(d, n)" in page and "A<\\/script>" in page, page
    assert call("/boards/..%2Fx")[0] == 404 and call("/boards/nope")[0] == 404 and call("/boards", tok="x")[0] == 401
    global DRILLS
    DRILLS = tmp / "drills"; DRILLS.mkdir(); (DRILLS / "q1.html").write_text("<p>drill</p>")
    assert b"q1" in urllib.request.urlopen(url + "/drill").read()  # no token needed
    assert urllib.request.urlopen(url + "/drill/q1").read() == b"<p>drill</p>"
    assert call("/drill/q1", {"answers": {"a": "k n"}}, tok="")[0] == 200
    assert json.loads((DRILLS / "q1.answers.json").read_text())["answers"] == {"a": "k n"}
    assert call("/drill/..%2Fx", {"answers": {}})[0] == 404 and call("/drill/nope", {"answers": {}})[0] == 404
    assert call("/drill/q1", {"x": 1})[0] == 400
    # /b: boards in plain Safari with the Pencil layer, answers + ink come back
    page = urllib.request.urlopen(url + "/b/algo").read()
    assert page.startswith(b"<h1>hi</h1>") and b"Send \\u2713" in page and b"algo" in urllib.request.urlopen(url + "/b").read()
    png = "data:image/png;base64," + base64.b64encode(b"\x89PNG fake").decode()
    assert call("/b/algo", {"answers": {"a": "x"}, "ink": png}, tok="")[0] == 200
    assert json.loads((BOARDS / "algo.answers.json").read_text())["answers"] == {"a": "x"}
    assert (BOARDS / "algo.ink.png").read_bytes() == b"\x89PNG fake"
    assert call("/b/..%2Fx", {"answers": {}})[0] == 404 and b"Drills" in urllib.request.urlopen(url + "/drill").read()

    # /components CRUD, confinement, auth
    global COMPONENTS
    COMPONENTS = tmp / "components"
    COMPONENTS.mkdir()
    def raw_call(method, path, data=None, tok="tok"):
        r = urllib.request.Request(url + path, data=data, method=method, headers={"Authorization": f"Bearer {tok}"})
        try:
            with urllib.request.urlopen(r) as res:
                return res.status, res.read(), dict(res.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)
    assert raw_call("GET", "/components", tok="bad")[0] == 401
    assert raw_call("PUT", "/components/a.html", b"<div>a</div>", tok="bad")[0] == 401
    assert raw_call("DELETE", "/components/a.html", tok="bad")[0] == 401
    assert call("/components") == (200, [])
    st, body, _ = raw_call("PUT", "/components/card.html", b"<div>hi</div>")
    assert st == 200 and json.loads(body)["name"] == "card.html", (st, body)
    st, body, hdrs = raw_call("GET", "/components/card.html")
    assert st == 200 and body == b"<div>hi</div>" and float(hdrs.get("X-Mtime", "0")) > 0, (st, body, hdrs)
    st, body, _ = raw_call("PUT", "/components/ui/pill.html", b"<span>pill</span>")
    assert st == 200 and json.loads(body)["name"] == "ui/pill.html"
    names = [c["name"] for c in call("/components")[1]]
    assert names == ["card.html", "ui/pill.html"], names
    assert raw_call("DELETE", "/components/card.html")[0] == 200
    assert raw_call("GET", "/components/card.html")[0] == 404
    assert raw_call("DELETE", "/components/card.html")[0] == 404
    # path traversal and invalid names rejected
    for bad in ("../escape.html", "..%2Fescape.html", "sub/../../escape.html", ".hidden.html", "notes.txt", ""):
        assert raw_call("GET", "/components/" + bad)[0] == 400, bad
        assert raw_call("PUT", "/components/" + bad, b"x")[0] == 400, bad
        assert raw_call("DELETE", "/components/" + bad)[0] == 400, bad

    assert call("/ask", {"q": ""})[0] == 400
    code, r = call("/ask", {"q": "hi", "source": "iphone"})
    assert code == 200 and r["answer"] == "echo hi" and r["session_id"] == "s1", r
    code, st = call("/stats")
    assert st["all"]["n"] == 1 and st["by_source"] == {"iphone": 1}, st
    code, h = call("/history")
    assert code == 200 and [c["q"] for c in h["chats"]] == ["hi"], h
    global UPLOADS
    UPLOADS = Path(tempfile.mkdtemp())
    jpg = base64.b64encode(b"\xff\xd8\xff\xe0fakejpeg").decode()
    code, r = call("/ask", {"q": "", "images": [jpg], "source": "iphone"})
    assert code == 200 and "attached 1 photo" in r["answer"] and str(UPLOADS) in r["answer"], r
    assert len(list(UPLOADS.iterdir())) == 1
    assert call("/history")[1]["chats"][-1]["q"] == "📷"
    assert call("/ask", {"q": "x", "images": [base64.b64encode(b"not an image").decode()]})[0] == 400
    assert all(len(f.stem) > 30 for f in UPLOADS.iterdir())  # uuid names
    old = UPLOADS / "old.jpg"
    old.write_bytes(b"x")
    os.utime(old, (time.time() - 8 * 86400,) * 2)
    save_images([jpg])
    assert not old.exists() and len(list(UPLOADS.iterdir())) == 2

    # kinds over HTTP + confirm/cancel
    code, r = call("/ask", {"q": "which", "source": "iphone"})
    assert code == 200 and r["kind"] == "question" and r["options"] == ["A", "B"] and r["answer"] == "Which one?" and r["action"] is None, r
    code, r = call("/ask", {"q": "email f", "source": "iphone", "mode": "text"})
    assert code == 200 and r["kind"] == "confirm" and r["answer"] == "I will email F." and r["action"]["summary"] == "Email F hi", r
    assert r["action"]["task"] == "Send F an email saying hi", r
    aid = r["action"]["id"]
    h = call("/history")[1]["chats"]
    assert h[-1]["kind"] == "confirm" and h[-1]["action"] == {"id": aid, "summary": "Email F hi", "task": "Send F an email saying hi", "live": True}, h[-1]
    assert h[0]["kind"] == "answer" and h[0]["options"] == [] and h[0]["action"] is None
    assert call("/confirm", {"id": "nope"})[0] == 404 and call("/confirm", {})[0] == 400
    code, r = call("/confirm", {"id": aid, "session": "s9"})
    assert code == 200 and r["kind"] == "answer" and r["session_id"] == "s1" and r["answer"].startswith(f"echo {NAME} confirmed") \
        and "Send F an email saying hi" in r["answer"], r
    assert call("/confirm", {"id": aid})[0] == 404  # single use
    h = call("/history")[1]["chats"]
    assert h[-1]["mode"] == "confirmed" and h[-1]["q"] == "\u2705 Email F hi" and h[-2]["action"]["live"] is False
    # rate-limited confirm stays retryable with the exact same payload
    aid_rl = call("/ask", {"q": "email rl", "source": "iphone"})[1]["action"]["id"]
    s.ask = lambda q, m, sid: {"answer": "", "error": "You've hit your 5-hour limit · resets 9:10pm", "session_id": sid, "ms": 5, "ok": 0, "model": "fake", "cost_usd": 0}
    code, r = call("/confirm", {"id": aid_rl})
    assert code == 502 and r.get("retryable") is True and s.pending.live(aid_rl), r
    s.ask = fake
    code, r = call("/confirm", {"id": aid_rl})
    assert code == 200 and "Send F an email saying hi" in r["answer"] and not s.pending.live(aid_rl), r
    # timed-out confirm is NOT restored (may have already executed outward side-effect)
    aid_to = call("/ask", {"q": "email to", "source": "iphone"})[1]["action"]["id"]
    s.ask = lambda q, m, sid: {"answer": "", "error": "Claude timed out", "session_id": sid, "ms": 5, "ok": 0, "model": "fake", "cost_usd": 0}
    code, r = call("/confirm", {"id": aid_to})
    assert code == 502 and not r.get("retryable") and not s.pending.live(aid_to), r
    s.ask = fake
    aid = call("/ask", {"q": "email g", "source": "iphone"})[1]["action"]["id"]
    assert call("/cancel", {"id": aid}) == (200, {"ok": True, "cancelled": True})
    assert call("/confirm", {"id": aid})[0] == 404 and call("/cancel", {"id": aid})[1]["cancelled"] is False
    assert call("/confirm", {"id": "x"}, tok="bad")[0] == 401 and call("/cancel", {"id": "x"}, tok="bad")[0] == 401

    # crash in ask -> 502 JSON, not a reset; oversize body -> 400 JSON, not a reset
    code, r = call("/ask", {"q": "crash", "source": "iphone"})
    assert code == 502 and "boom" in r["error"] and r["kind"] == "answer", r
    global MAX_BODY
    MAX_BODY, big = 1000, MAX_BODY
    assert call("/ask", {"q": "y" * 5000}) == (400, {"error": "bad request: too big"})
    MAX_BODY = big

    # phone hangs up before the reply: no traceback, row still logged
    import io, socket, contextlib
    n = call("/stats")[1]["all"]["n"]
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        k = socket.create_connection(("127.0.0.1", s.server_port))
        k.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")  # RST on close
        body = json.dumps({"q": "slow", "source": "iphone"}).encode()
        k.sendall(b"POST /ask HTTP/1.1\r\nAuthorization: Bearer tok\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        s.ask = lambda q, m, sid: (time.sleep(0.5), fake(q, m, sid))[1]
        k.close()
        time.sleep(1.5)
    s.ask = fake
    assert call("/stats")[1]["all"]["n"] == n + 1
    assert "Traceback" not in err.getvalue() and "hung up" in err.getvalue(), err.getvalue()
    s.shutdown()
    print("selftest ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    elif "--ip" in sys.argv:
        print(HOST or tailscale_ip())
    else:
        HOST = HOST or tailscale_ip()
        s = serve(HOST)
        print(f"scout listener on http://{HOST}:{PORT} model={MODEL} db={DB}", file=sys.stderr, flush=True)
        s.serve_forever()
