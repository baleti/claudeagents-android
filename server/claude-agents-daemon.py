#!/usr/bin/env python3
"""claude-agents: HTTP bridge between this machine's tmux/claude sessions and
the Claude Agents Android app, over a private tunnel (WireGuard or
equivalent) only.

Security model:
  - socket bound to the tunnel interface IP only, never 0.0.0.0
  - peer IP must be in ALLOWED_SUBNET
  - NO token auth (removed 2026-11-07): any peer on the WireGuard subnet may connect
  - an Origin header that is not this host -> reject (cross-site protection)
  - no CORS headers, ever
  - naive per-IP rate limit on mutating endpoints
  - token itself is never logged
"""
import base64
import hmac
import http.server
import ipaddress
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid as uuid_mod
import zlib
from array import array
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CONFIG_DIR = HOME / ".config" / "claude-agents"
TOKEN_FILE = CONFIG_DIR / "token"
LIVE_FILE = CONFIG_DIR / "live-sessions.json"
QUEUE_DIR = CONFIG_DIR / "queue"
DELIVERED_FILE = CONFIG_DIR / "delivered.json"
LOG_FILE = CONFIG_DIR / "daemon.log"
UPLOADS_DIR = CONFIG_DIR / "uploads"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25MB -- images and small files; not meant for video
MAX_UPLOAD_FILES = 10  # per message
UPLOAD_RATE_LIMIT = 10  # per 60s window, tighter than plain /send (bigger payloads, disk writes)
UPLOAD_RETENTION_SEC = 30 * 86400  # sweep uploads older than this (see prune_old_uploads)
PROJECTS_DIR = HOME / ".claude" / "projects"

# Real ceiling, not a guess: every genuine "Prompt is too long" failure
# found across this account's own transcript history (grep for
# isApiErrorMessage+invalid_request) landed with context_tokens at
# 974,041-977,494 -- consistently ~976K, not the plain-Sonnet 200K window a
# first guess assumed (confirmed wrong live 2026-09-08: a real, otherwise-
# healthy conversation sat at 252K tokens with the banner already claiming
# "127% full"). This account's sessions clearly run with a ~1M token
# context window. 1_000_000 here (not the exact 976K figure) leaves a
# little headroom so the banner reads "getting close" rather than "already
# over" right at the point real conversations have actually failed.
CONTEXT_WINDOW_TOKENS = 1_000_000
CONTEXT_WARN_PCT = 80

def _env_or_fatal(name):
    val = os.environ.get(name)
    if not val:
        sys.stderr.write(f"claude-agents: {name} must be set (see README) - refusing to start\n")
        raise SystemExit(1)
    return val


BIND_IP = _env_or_fatal("CLAUDE_AGENTS_BIND_IP")
PORT = int(os.environ.get("CLAUDE_AGENTS_PORT", "8790"))
ALLOWED_SUBNET = ipaddress.ip_network(_env_or_fatal("CLAUDE_AGENTS_ALLOWED_SUBNET"))

ACCOUNT_DIRS = {"claude": HOME / ".claude", "claude2": HOME / ".claude2", "claude3": HOME / ".claude3", "claude4": HOME / ".claude4", "claude5": HOME / ".claude5", "claude6": HOME / ".claude6", "claude7": HOME / ".claude7", "claude-ksr": HOME / ".claude-ksr", "claude9": HOME / ".claude9"}
# Accounts 2-7 symlink projects/ to ~/.claude/projects; any with their own
# real directory, so every distinct one is read (primary first).
PROJECTS_DIRS = []
for _d in [PROJECTS_DIR] + [d / "projects" for d in ACCOUNT_DIRS.values()]:
    if _d.is_dir() and _d.resolve() not in [x.resolve() for x in PROJECTS_DIRS]:
        PROJECTS_DIRS.append(_d)

WEB_DIR = Path(__file__).resolve().parent / "web"
USAGE_STATE_FILE = HOME / ".cache" / "claude-usage" / "state.json"

# Base query (query-dsl.md "/base-query"): one standing query string shared by every client (web, Android, and the
# CTRL+ALT+c panel, which reads/writes these same two files). Plain text + a JSON list of every previous value.
BASE_QUERY_FILE = Path.home() / ".cache" / "quickshell" / "claude-usage-query-default.txt"
BASE_QUERY_HISTORY_FILE = Path.home() / ".cache" / "quickshell" / "claude-usage-base-query-history.json"


def base_query_get() -> dict:
    try:
        q = BASE_QUERY_FILE.read_text().strip()
    except Exception:
        q = ""
    try:
        h = json.loads(BASE_QUERY_HISTORY_FILE.read_text())
        h = [x for x in h if isinstance(x, str)] if isinstance(h, list) else []
    except Exception:
        h = []
    return {"query": q, "history": h}


def base_query_set(q: str) -> dict:
    cur = base_query_get()
    prev = cur["query"]
    h = cur["history"]
    if q and prev and prev != q and prev not in h:
        h = [prev] + h  # the outgoing value may predate the history file
    if q:
        h = ([q] + [x for x in h if x != q])[:100]
    BASE_QUERY_FILE.parent.mkdir(parents=True, exist_ok=True)
    BASE_QUERY_FILE.write_text(q)
    BASE_QUERY_HISTORY_FILE.write_text(json.dumps(h))
    return {"query": q, "history": h}

WEB_STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
              "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json")}
# The shared picker-query engine (the same file the quickshell panels import), served to the web page so its search
# box parses exactly the DSL of the Ctrl+Alt+C panel. See _serve_dsl.
DSL_JS = HOME / ".config" / "quickshell" / "lib" / "dsl.js"
CLAUDE_HISTORY = HOME / "bin" / "claude-history"
_fts_cache = {}      # query -> (time, {session_id: score}); `/fts` answers from claude-history are reused for a minute
CLAUDE_INDEX_META = HOME / ".cache" / "indexes" / "claude" / "meta.json"   # sid -> {title, cwd, msgs, tokens, mtime}, kept by claude-fts-index
_claude_meta_cache = {"mtime": None, "value": {}}


def _claude_index_meta():
    """The desktop index's per-conversation metadata, re-read only when the file changes; {} if it is missing or broken."""
    try:
        m = CLAUDE_INDEX_META.stat().st_mtime
    except OSError:
        return {}
    if m != _claude_meta_cache["mtime"]:
        try:
            _claude_meta_cache.update(mtime=m, value=json.loads(CLAUDE_INDEX_META.read_text()))
        except (OSError, ValueError):
            return {}
    return _claude_meta_cache["value"]

CLAUDE_PROC_RE = re.compile(r'(^|/)claude(\s|$)')

_log_lock = threading.Lock()


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n"
    with _log_lock:
        with open(LOG_FILE, "a") as f:
            f.write(line)
    sys.stderr.write(line)


# ---------------------------------------------------------------------------
# Token + account map
# ---------------------------------------------------------------------------

def load_or_create_token():
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    tok = secrets.token_hex(32)
    TOKEN_FILE.write_text(tok + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    print(f"[claude-agents] generated pairing token: {tok}")
    print(f"[claude-agents] (also saved to {TOKEN_FILE}, 0600)")
    return tok


def build_account_map():
    """accountUuid -> {dir_key, label, email}"""
    m = {}
    for key, d in ACCOUNT_DIRS.items():
        cfg = d / ".claude.json"
        if not cfg.exists():
            continue
        try:
            data = json.loads(cfg.read_text())
        except Exception as e:
            log(f"account-map: failed to parse {cfg}: {e}")
            continue
        oa = data.get("oauthAccount") or {}
        uuid = oa.get("accountUuid")
        if uuid:
            m[uuid] = {
                "dir_key": key,
                "label": "claude1" if key == "claude" else "ksr" if key == "claude-ksr" else key,  # account number, not the user name (email stays in "email")
                "email": oa.get("emailAddress"),
            }
    return m


TOKEN = load_or_create_token()
ACCOUNT_MAP = build_account_map()
log(f"account map loaded: {[(v['dir_key'], v['email']) for v in ACCOUNT_MAP.values()]}")


# ---------------------------------------------------------------------------
# Live-session scanning (tmux panes -> claude process -> account/session id)
# ---------------------------------------------------------------------------

_live_lock = threading.Lock()
_live_sessions = {}  # session_id -> {account, dir_key, pane, confidence}


def scan_tmux_panes():
    try:
        out = subprocess.run(
            ["tmux", "list-panes", "-a", "-F",
             "#{pane_id}\t#{pane_pid}\t#{session_name}:#{window_index}.#{pane_index}"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as e:
        log(f"tmux list-panes failed: {e}")
        return []
    panes = []
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            try:
                panes.append({"pane_id": parts[0], "pid": int(parts[1]), "target": parts[2]})
            except ValueError:
                pass
    return panes


def build_proc_tree():
    try:
        out = subprocess.run(["ps", "-eo", "pid,ppid,args"], capture_output=True, text=True, timeout=5).stdout
    except Exception as e:
        log(f"ps failed: {e}")
        return {}, defaultdict(list)
    procs = {}
    children = defaultdict(list)
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        args = parts[2]
        procs[pid] = (ppid, args)
        children[ppid].append(pid)
    return procs, children


def find_claude_descendants(root_pid, procs, children):
    stack = [root_pid]
    seen = set()
    matches = []
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        info = procs.get(pid)
        if info:
            _, args = info
            if CLAUDE_PROC_RE.search(args):
                matches.append(pid)
        stack.extend(children.get(pid, []))
    # prefer a match that carries an explicit --resume/--session-id
    def score(pid):
        _, args = procs[pid]
        return 1 if ("--resume" in args or "--session-id" in args) else 0
    matches.sort(key=score, reverse=True)
    return matches


def read_proc_cmdline(pid):
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return [p.decode("utf-8", "ignore") for p in raw.split(b"\0") if p]
    except Exception:
        return []


def read_proc_environ(pid):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        env = {}
        for entry in raw.split(b"\0"):
            if not entry:
                continue
            k, _, v = entry.partition(b"=")
            env[k.decode("utf-8", "ignore")] = v.decode("utf-8", "ignore")
        return env
    except Exception:
        return {}


def read_proc_cwd(pid):
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        return None


def cwd_to_project_dir(cwd, dir_key=None):
    if not cwd:
        return None
    name = cwd.replace("/", "-")
    own = ACCOUNT_DIRS.get(dir_key, HOME) / "projects" / name
    if own.is_dir():
        return own
    return PROJECTS_DIR / name


_owner_scan_state = {}  # path -> {"off": int, "owner": str|None, "bridge": str|None}


def owner_account_uuid_of_jsonl(path):
    # Preferred: the "session-owner" line Claude Code writes at the top when a
    # session is created (the account that really owns it). Fallback: the first
    # "bridge-session" owner. That one is appended later and can name whatever
    # account a RESUME ran under, so it is only a fallback. Neither is reliably
    # in the first few lines, so scan the file, json-parsing only marker lines.
    #
    # This runs for every live session on every 5s scan tick, and transcripts
    # reach 100+ MB, so the scan is incremental: per-path state remembers the
    # byte offset already covered (only complete lines) and later calls read
    # just the appended bytes. A found session-owner is final.
    key = str(path)
    st = _owner_scan_state.get(key)
    if st is None:
        st = _owner_scan_state[key] = {"off": 0, "owner": None, "bridge": None}
    if st["owner"]:
        return st["owner"]
    try:
        if os.path.getsize(path) < st["off"]:  # truncated/rewritten
            st.update(off=0, owner=None, bridge=None)
        with open(path, "rb") as f:
            f.seek(st["off"])
            while True:
                line = f.readline()
                if not line or not line.endswith(b"\n"):
                    break  # EOF or partial trailing line: pick up next tick
                st["off"] += len(line)
                if b'"session-owner"' in line:
                    kind, k = "session-owner", "accountUuid"
                elif st["bridge"] is None and b'"bridge-session"' in line:
                    kind, k = "bridge-session", "ownerAccountUuid"
                else:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") == kind and d.get(k):
                    if kind == "session-owner":
                        st["owner"] = d[k]
                        return st["owner"]
                    st["bridge"] = d[k]
    except Exception:
        pass
    return st["bridge"]


def account_dir_key_of_session(session_id):
    """Fallback when a transcript carries no bridge-session owner: the profile
    whose .claude.json lists it as a project's lastSessionId (newest wins),
    else one that has a session-env/<id> dir. None if nothing matches."""
    best = None
    for key, d in ACCOUNT_DIRS.items():
        try:
            cj = d / ".claude.json"
            mt = cj.stat().st_mtime
            projs = json.loads(cj.read_text()).get("projects") or {}
            if any((v or {}).get("lastSessionId") == session_id for v in projs.values()):
                if best is None or mt > best[0]:
                    best = (mt, key)
        except Exception:
            continue
    if best:
        return best[1]
    for key, d in ACCOUNT_DIRS.items():
        if (d / "session-env" / session_id).exists():
            return key
    return None


def account_dir_key_from_config_dir(path_str):
    if not path_str:
        return "claude"
    p = Path(path_str)
    name = p.name
    return name if name in ACCOUNT_DIRS else "claude"


TMUX_PANE_ID_RE = re.compile(r"(%\d+)")


def is_pid_alive(pid):
    try:
        return Path(f"/proc/{int(pid)}").is_dir()
    except Exception:
        return False


def _proc_state(pid):
    """Single-char /proc/<pid>/stat state ('T' = job-control stopped)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rest = raw[raw.rfind(")") + 2:].split()
    return rest[0] if rest else None


def _is_cgroup_frozen(pid):
    """True if pid was suspended by tmux's freeze-process-cgroup-toggle.sh
    (lives in a tmux-freeze-<pid> cgroup v2 dir with cgroup.freeze == 1).
    Not visible in /proc/<pid>/stat (still 'S'), and a frozen process can't
    update its own sessions/<pid>.json, so the file's self-reported status
    would keep saying busy/idle. Same check as claude-usage-daemon.py."""
    try:
        line = Path(f"/proc/{pid}/cgroup").read_text().splitlines()[0]
    except (OSError, IndexError):
        return False
    if not line.startswith("0::"):
        return False
    relpath = line[3:]
    if Path(relpath).name != f"tmux-freeze-{pid}":
        return False
    try:
        return Path(f"/sys/fs/cgroup{relpath}/cgroup.freeze").read_text().strip() == "1"
    except OSError:
        return False


def scan_sessions_registry():
    """Primary, authoritative live-session source: each account's own
    ~/.claudeN/sessions/<pid>.json (Claude Code's own registry of its
    currently-running processes -- confirmed present and populated live)
    carries a "tmux" field like "812:@1194.%2225". The trailing %NNNN is
    tmux's own *stable* global pane id, immune to the pane-index drift that
    scan_tmux_panes' "session:window.pane" targets are vulnerable to.

    Confirmed live 2026-09-08 as the actual cause of a reported-critical
    bug (a sent message and its response never appearing in the app):
    this function did not exist in the deployed daemon at all -- despite
    being described as already built in an earlier session's own notes --
    so every live-session resolution went through scan_live_sessions'
    positional-target fallback below. A window's pane arrangement changed
    at some point after this session's own pane (%2225) was first
    resolved, and the stale positional target "812:0.0" silently started
    pointing at a *different* pane (%117, a different claude process
    entirely) -- tmux send-keys still returns success against a
    syntactically valid target, so nothing ever signaled the mismatch;
    the message was really typed, just into the wrong live session, while
    this one saw nothing.
    """
    result = {}
    for dir_key, base in ACCOUNT_DIRS.items():
        sessions_dir = base / "sessions"
        if not sessions_dir.is_dir():
            continue
        for f in sessions_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text())
            except Exception:
                continue
            pid = data.get("pid")
            session_id = data.get("sessionId")
            tmux_field = data.get("tmux")
            if not (pid and session_id and tmux_field and is_pid_alive(pid)):
                continue
            m = TMUX_PANE_ID_RE.search(tmux_field)
            if not m:
                continue
            if _is_cgroup_frozen(pid):
                status = "frozen"
            elif _proc_state(pid) == "T":
                status = "stopped"
            else:
                status = data.get("status")
            _record_live(result, session_id, dir_key, m.group(1), "exact", status=status)
    return result


def scan_live_sessions():
    # Authoritative first -- see scan_sessions_registry's docstring for why
    # this must win over anything positional. The proc-tree scan below only
    # fills in sessions it didn't already resolve (e.g. a session started
    # by something other than this machine's normal launch path, with no
    # sessions/<pid>.json of its own).
    result = scan_sessions_registry()
    panes = scan_tmux_panes()
    procs, children = build_proc_tree()
    # pending[proj_dir] = list of (pane_id, dir_key) with no explicit session
    # id yet -- resolved below only when a cwd has exactly one candidate
    # pane, since with several sibling panes sharing a cwd there is no
    # external way to tell them apart and guessing risks routing a reply
    # into the wrong conversation.
    pending = defaultdict(list)
    for pane in panes:
        candidates = find_claude_descendants(pane["pid"], procs, children)
        if not candidates:
            continue
        pid = candidates[0]
        argv = read_proc_cmdline(pid)
        session_id = None
        for i, a in enumerate(argv):
            if a in ("--resume", "--session-id") and i + 1 < len(argv):
                candidate = argv[i + 1]
                if re.fullmatch(r"[0-9a-fA-F-]{36}", candidate):
                    session_id = candidate
                    break
        if session_id and session_id in result:
            continue  # already resolved authoritatively above
        env = read_proc_environ(pid)
        dir_key = account_dir_key_from_config_dir(env.get("CLAUDE_CONFIG_DIR"))
        # pane["pane_id"] (stable "%N"), never pane["target"] (positional
        # "session:window.pane") -- see scan_sessions_registry's docstring.
        if session_id:
            _record_live(result, session_id, dir_key, pane["pane_id"], "exact")
        else:
            cwd = read_proc_cwd(pid)
            proj_dir = cwd_to_project_dir(cwd, dir_key)
            if proj_dir and proj_dir.is_dir():
                pending[str(proj_dir)].append((pane["pane_id"], dir_key))
    for proj_dir_str, group in pending.items():
        if len(group) != 1:
            continue  # ambiguous cwd shared by multiple live panes -- skip
        pane_id, dir_key = group[0]
        jsonls = sorted(Path(proj_dir_str).glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if jsonls:
            sid = jsonls[0].stem
            if sid not in result:
                _record_live(result, sid, dir_key, pane_id, "cwd-heuristic")
    return result


def _record_live(result, session_id, dir_key, pane_target, confidence, status=None):
    # cross-check / refine account via the transcript's own owner uuid, when resolvable
    jsonl_path = PROJECTS_DIR_glob_by_id(session_id)
    if jsonl_path:
        uuid = owner_account_uuid_of_jsonl(jsonl_path)
        if uuid and uuid in ACCOUNT_MAP:
            dir_key = ACCOUNT_MAP[uuid]["dir_key"]
    result[session_id] = {
        "dir_key": dir_key,
        "pane": pane_target,
        "confidence": confidence,
        # "busy" / "idle" -- Claude Code's own sessions/<pid>.json already
        # tracks this (it's what a "processing" indicator would otherwise
        # have to guess at from transcript activity); only available for
        # sessions resolved via scan_sessions_registry, which is the only
        # place that file is actually read. None for the proc-tree
        # fallback -- the client treats that as "unknown", not "idle".
        "status": status,
    }


_jsonl_index_cache = {"mtime": 0, "index": {}}


def _projects_signature():
    # A new file inside an *existing* account subdirectory (the common case:
    # ~/.claude/projects/<cwd>/<new-session>.jsonl, where <cwd> already has
    # older sessions in it) only bumps that subdirectory's own mtime, not
    # PROJECTS_DIR's - confirmed live (2026-09-05) that using PROJECTS_DIR's
    # mtime alone left a brand-new session's transcript invisible to this
    # index for as long as no *unrelated* top-level project directory
    # happened to appear. Taking the max mtime across every subdirectory
    # (plus PROJECTS_DIR itself, so a new subdirectory is caught too) fixes
    # detection without turning this into a full recursive walk.
    try:
        mtimes = []
        for root in PROJECTS_DIRS:
            mtimes.append(root.stat().st_mtime)
            mtimes += [d.stat().st_mtime for d in root.iterdir() if d.is_dir()]
    except Exception:
        return 0.0
    return max(mtimes, default=0.0)


def PROJECTS_DIR_glob_by_id(session_id):
    # cheap cached id -> path index, rebuilt if the projects dir changed
    signature = _projects_signature()
    if signature != _jsonl_index_cache["mtime"]:
        idx = {}
        try:
            for root in PROJECTS_DIRS:
                for d in root.iterdir():
                    if d.is_dir():
                        for f in d.glob("*.jsonl"):
                            idx.setdefault(f.stem, f)
        except Exception:
            pass
        _jsonl_index_cache["mtime"] = signature
        _jsonl_index_cache["index"] = idx
    return _jsonl_index_cache["index"].get(session_id)


def drain_queue(live_sessions):
    if not QUEUE_DIR.exists():
        return
    for qfile in QUEUE_DIR.glob("*.jsonl"):
        session_id = qfile.stem
        info = live_sessions.get(session_id)
        if not info:
            continue
        try:
            lines = qfile.read_text().splitlines()
        except Exception:
            continue
        if not lines:
            continue
        remaining = []
        for line in lines:
            try:
                item = json.loads(line)
            except Exception:
                continue
            ok = send_to_pane(info["pane"], item.get("text", ""))
            if not ok:
                remaining.append(line)
                # if the pane vanished mid-drain, stop trying the rest this round
                break
        if remaining:
            qfile.write_text("\n".join(remaining) + "\n")
        else:
            qfile.unlink(missing_ok=True)


def _pane_input_box_text(pane_target):
    """Text currently sitting in Claude Code's own input box (the `> ...`
    line the CLI draws bounded by its own horizontal-rule border), or None
    if it can't be determined. Used only to verify Enter actually
    registered -- tmux send-keys reporting success only means the
    keystroke was injected into the pty, not that the TUI acted on it."""
    try:
        out = subprocess.run(
            ["tmux", "capture-pane", "-t", pane_target, "-p"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
    except Exception:
        return None
    lines = out.rstrip("\n").split("\n")

    def is_rule(s):
        # Claude draws the border pure, or with a session-name label embedded
        # ("──── helper-adb ─") -- both start with a run of rule characters.
        return bool(s) and (set(s) <= {"─", "-"} or s.startswith("───"))

    # The input box is bounded by its own top and bottom horizontal-rule
    # border, always drawn even when the box is empty -- the LAST two rule
    # lines in the pane are always that pair (confirmed live 2026-09-09:
    # scanning backward for the first rule line hit the box's *bottom*
    # border first, immediately below the status-bar footer that follows
    # it on screen, before ever reaching the "❯ ..." line above it --
    # always returned "nothing pending" even when something plainly was).
    rule_indices = [i for i, l in enumerate(lines) if is_rule(l.strip())]
    if len(rule_indices) < 2:
        return None
    top, bottom = rule_indices[-2], rule_indices[-1]
    for line in lines[top + 1:bottom]:
        stripped = line.strip()
        if stripped[:1] in ("❯", ">"):  # "❯" (Claude Code's own prompt glyph) or a plain ">"
            return stripped[1:].strip()
    return None


def _input_box_all_text(pane_target):
    """Every line of Claude's input box (multi-line prompts included), or
    None if the box can't be located."""
    out = _pane_text(pane_target)
    lines = out.rstrip("\n").split("\n")

    def is_rule(s):
        return bool(s) and (set(s) <= {"─", "-"} or s.startswith("───"))

    rules = [i for i, l in enumerate(lines) if is_rule(l.strip())]
    if len(rules) < 2:
        return None
    body = [l.strip() for l in lines[rules[-2] + 1:rules[-1]]]
    if body and body[0][:1] in ("❯", ">"):
        body[0] = body[0][1:].strip()
    else:
        return None
    text = "\n".join(body).strip()
    # Fresh sessions show a greyed placeholder in an empty box.
    if re.fullmatch(r'Try "[^"\n]*"', text):
        return ""
    return text


def clear_input_box(pane_target, max_presses=80):
    """Empties Claude's input box. Ctrl+U deletes just one line at a time in
    a multi-line prompt, so repeat until the whole box reads empty. Only
    call when anything in the box is known to be unwanted (e.g. the prompt
    the TUI puts back after a rewind). Returns True if the box is empty.
    A pane left in tmux copy mode swallows the keys (Ctrl+U would scroll),
    and a momentarily unreadable box (mid-redraw) is retried, not fatal."""
    try:
        if subprocess.run(["tmux", "display-message", "-p", "-t", pane_target, "#{pane_in_mode}"],
                          capture_output=True, text=True, timeout=5).stdout.strip() == "1":
            subprocess.run(["tmux", "send-keys", "-t", pane_target, "-X", "cancel"], timeout=5)
    except Exception:
        pass
    unreadable = 0
    for n in range(max_presses):
        text = _input_box_all_text(pane_target)
        if text is None:
            unreadable += 1
            if unreadable > 10:
                return False
            time.sleep(0.15)
            continue
        if not text:
            return True
        # every 5th stubborn round also try select-to-line-start + kill (C-a C-k)
        _tmux_keys(pane_target, "C-a", "C-k") if n and n % 5 == 0 else _tmux_keys(pane_target, "C-u")
        time.sleep(0.08)
    return _input_box_all_text(pane_target) == ""


FREEZE_TOGGLE_SCRIPT = os.path.expanduser("~/.config/tmux/scripts/freeze-process-cgroup-toggle.sh")


def thaw_pane_if_frozen(pane_target):
    """A cgroup-frozen claude never reads its pty, so text sent to it would
    just sit there and the session looks stuck. The tmux freeze script sets
    pane option @frozen=1 and its toggle flushes stale pty input before
    thawing, so reuse it (only when frozen -- it is a toggle)."""
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane_target, "#{@frozen} #{pane_pid}"],
            capture_output=True, text=True, timeout=5).stdout.split()
        if len(out) == 2 and out[0] == "1":
            subprocess.run(["sh", FREEZE_TOGGLE_SCRIPT, out[1], pane_target], check=True, timeout=10)
            log(f"thawed frozen pane {pane_target} before delivering text")
            time.sleep(0.3)
    except Exception as e:
        log(f"thaw_pane_if_frozen({pane_target}) failed: {e}")


def send_to_pane(pane_target, text):
    thaw_pane_if_frozen(pane_target)
    # A pane left in tmux copy/view mode (user scrolled back) swallows
    # send-keys as copy-mode commands, so the text never reaches claude
    # while tmux still reports success. Leave the mode first.
    try:
        if subprocess.run(["tmux", "display-message", "-p", "-t", pane_target, "#{pane_in_mode}"],
                          capture_output=True, text=True, timeout=5).stdout.strip() == "1":
            subprocess.run(["tmux", "send-keys", "-t", pane_target, "-X", "cancel"], timeout=5)
            log(f"cancelled copy mode on {pane_target} before delivering text")
    except Exception as e:
        log(f"copy-mode check on {pane_target} failed: {e}")
    try:
        subprocess.run(["tmux", "send-keys", "-t", pane_target, "-l", "--", text],
                        check=True, timeout=5)
        # A bare "Enter" sent immediately after the literal-text paste can
        # race Claude Code's own TUI (still processing the bracketed-paste
        # block) and get silently swallowed -- confirmed live 2026-09-09: a
        # real message sat typed-but-unsubmitted in a pane for over 11
        # hours, with tmux send-keys itself reporting success both times
        # and nothing anywhere signaling the Enter never actually
        # registered. The fixed delay narrows the race; the verify-and-
        # retry loop below closes it -- Enter is idempotent against an
        # already-submitted message (pressing it again on an empty prompt
        # is a harmless no-op), so retrying is safe even if the check
        # itself is wrong.
        time.sleep(0.15)
        for attempt in range(3):
            subprocess.run(["tmux", "send-keys", "-t", pane_target, "Enter"], check=True, timeout=5)
            time.sleep(0.3)
            pending = _pane_input_box_text(pane_target)
            # An empty (or unreadable) input box means it submitted --
            # anything still sitting in it, whether or not it looks exactly
            # like what we sent, means Enter didn't take and is worth
            # another try.
            if not pending:
                return True
            log(f"send_to_pane({pane_target}): Enter attempt {attempt + 1} didn't submit (still pending: {pending[:60]!r}), retrying")
        log(f"send_to_pane({pane_target}): text still appears unsubmitted after 3 Enter attempts -- reporting delivered anyway (tmux itself succeeded); reconcileDeliveredOutbox on the client only retires the row once the real message actually appears")
        return True
    except Exception as e:
        log(f"send_to_pane({pane_target}) failed: {e}")
        return False


# ---------------------------------------------------------------------------
# AskUserQuestion: surfacing the pending question + answering it via keystrokes
#
# Sessions run with --dangerously-skip-permissions, so the only thing that
# ever blocks on a human is the AskUserQuestion tool. Its TUI (verified live
# 2026-10-01, claude 2.1.286): one tab per question, options numbered 1..n
# plus "Type something" (n+1) and "Chat about this" (n+2). Single-select: the
# digit picks AND advances. Multi-select: digits toggle, Right advances. The
# last screen is "Review your answers" where "1" = Submit answers. Choosing
# "Type something" and typing text then Enter supplies a free-text answer.
# ---------------------------------------------------------------------------

def find_pending_question(path, max_tail=400_000):
    """The latest AskUserQuestion tool_use in the transcript that has no
    tool_result yet, as {"id", "questions"}, else None. Reads only the file
    tail -- a pending question is by definition at the very end."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - max_tail))
            data = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return None
    lines = data.split("\n")
    answered = set()
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        content = (d.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                answered.add(b.get("tool_use_id"))
            elif b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                if b.get("id") in answered:
                    return None
                qs = (b.get("input") or {}).get("questions")
                if not isinstance(qs, list) or not qs:
                    return None
                out = []
                for q in qs:
                    if not isinstance(q, dict):
                        continue
                    out.append({
                        "question": str(q.get("question", "")),
                        "header": str(q.get("header", "")),
                        "multi": bool(q.get("multiSelect")),
                        "options": [
                            {"label": str(o.get("label", "")), "description": str(o.get("description", ""))}
                            for o in (q.get("options") or []) if isinstance(o, dict)
                        ],
                    })
                return {"id": b.get("id"), "questions": out}
    return None


def _pane_text(pane_target):
    try:
        return subprocess.run(["tmux", "capture-pane", "-t", pane_target, "-p"],
                              capture_output=True, text=True, timeout=5, check=True).stdout
    except Exception:
        return ""


def _tmux_keys(pane_target, *keys, literal=False):
    cmd = ["tmux", "send-keys", "-t", pane_target]
    if literal:
        cmd += ["-l", "--"]
    subprocess.run(cmd + list(keys), check=True, timeout=5)


def answer_question(pane_target, question, answers):
    """Drive the AskUserQuestion TUI. answers: one dict per question,
    {"selected": [1-based option numbers], "other": "free text" | None}.
    Returns (ok, error)."""
    qs = question["questions"]
    if len(answers) != len(qs):
        return False, "answer count mismatch"
    thaw_pane_if_frozen(pane_target)
    screen = _pane_text(pane_target)
    if "Esc to cancel" not in screen or "Enter to select" not in screen:
        return False, "question not on screen"
    for q, a in zip(qs, answers):
        n = len(q["options"])
        sel = [i for i in (a.get("selected") or []) if isinstance(i, int) and 1 <= i <= n]
        other = (a.get("other") or "").strip() or None
        if not sel and not other:
            return False, "empty answer"
        if not q["multi"] and len(sel) + (1 if other else 0) != 1:
            return False, "single-select needs exactly one answer"
    try:
        for q, a in zip(qs, answers):
            n = len(q["options"])
            sel = [i for i in (a.get("selected") or []) if isinstance(i, int) and 1 <= i <= n]
            other = (a.get("other") or "").strip() or None
            if q["multi"]:
                for i in sel:
                    _tmux_keys(pane_target, str(i))
                    time.sleep(0.15)
                if other:
                    _tmux_keys(pane_target, str(n + 1))
                    time.sleep(0.2)
                    _tmux_keys(pane_target, other, literal=True)
                    time.sleep(0.2)
                    _tmux_keys(pane_target, "Enter")
                    time.sleep(0.3)
                _tmux_keys(pane_target, "Right")
            elif other:
                _tmux_keys(pane_target, str(n + 1))
                time.sleep(0.2)
                _tmux_keys(pane_target, other, literal=True)
                time.sleep(0.2)
                _tmux_keys(pane_target, "Enter")
            else:
                _tmux_keys(pane_target, str(sel[0]))
            time.sleep(0.4)
        # Review screen: "1" = Submit answers. Poll rather than assume it
        # appeared (a lone single-select may skip straight past it).
        for _ in range(10):
            screen = _pane_text(pane_target)
            if "Submit answers" in screen:
                _tmux_keys(pane_target, "1")
                time.sleep(0.5)
                break
            if "Esc to cancel" not in screen:
                break
            time.sleep(0.3)
    except Exception as e:
        log(f"answer_question({pane_target}) failed: {e}")
        return False, "tmux failed"
    return True, None


def dismiss_question(pane_target):
    try:
        _tmux_keys(pane_target, "Escape")
        return True
    except Exception:
        return False



# A message that is only an exit command closes the session; it must never auto-resume a closed one.
_EXIT_WORDS = {"exit", "quit", "/exit", "/quit"}
# One file per deliberately closed session (mtime = when); also written by ~/bin/exit-session.
EXITED_DIR = HOME / ".cache" / "claude-agents" / "exited"


def mark_exited(session_id):
    try:
        EXITED_DIR.mkdir(parents=True, exist_ok=True)
        (EXITED_DIR / session_id).touch()
    except OSError as e:
        log(f"mark_exited({session_id}) failed: {e}")


def exited_at(session_id):
    try:
        return (EXITED_DIR / session_id).stat().st_mtime
    except OSError:
        return None


CLIENT_NOTES_FILE = CONFIG_DIR / "client-notes.json"
_CLIENT_NOTE_RE = re.compile(r"\A\s*\[client: .*?No reply to this note is needed\.\]\s*", re.S)
_CLIENT_NOTES = {
    "android-app": "Claude Agents Android app. It renders markdown images inline (animated GIFs play). To show an image write "
                   "![alt](/absolute/path/to/file.png) on its own line, a local file under the home dir or /tmp; several in a row "
                   "become a swipeable carousel that opens fullscreen on tap. Screenshots you Read are shown to the user too. "
                   "No reply to this note is needed.",
    "web": "Claude Agents web app. It renders markdown images inline (animated GIFs play). To show an image write "
           "![alt](/absolute/path/to/file.png) on its own line, a local file under the home dir or /tmp; several in a row "
           "become a horizontal carousel that opens in a fullscreen viewer on click. Screenshots you Read are shown to the user too. "
           "No reply to this note is needed.",
}


def client_note(client):
    n = _CLIENT_NOTES.get(client or "")
    return f"[client: {n}]" if n else ""


def with_client_note(session_id, text, client, force=False):
    """Prefix `text` with a one-line description of the client's display capabilities, once per (session, client)
    (always for a freshly spawned session). Slash commands are left untouched. Hidden again by parse_transcript_line."""
    note = client_note(client)
    if not note or text.lstrip().startswith("/"):
        return text
    try:
        seen = json.loads(CLIENT_NOTES_FILE.read_text())
    except Exception:
        seen = {}
    if not force and seen.get(session_id) == client:
        return text
    seen[session_id] = client
    try:
        CLIENT_NOTES_FILE.write_text(json.dumps(seen))
    except Exception:
        pass
    return f"{note}\n{text}"


def deliver_text_to_conversation(session_id, text, msg_id, ip, log_prefix="send", client=None):
    """Shared by /send and /attachments: deliver `text` into the
    conversation's live tmux pane if one exists, else durably queue it --
    same idempotency (msg_id replay, see record_send_result/
    lookup_send_result) and result shape either caller needs, so an
    attachment's reference line gets exactly the same delivery guarantees
    a plain text message does."""
    if msg_id:
        replay = lookup_send_result(msg_id)
        if replay is not None:
            log(f"{log_prefix}: replay id={msg_id} for {session_id} from {ip} (already handled, not re-sent)")
            replay = dict(replay)
            replay["replayed"] = True
            return replay

    pend = PENDING_SPAWNS.get(session_id)
    if pend is not None:
        pend.wait(60)   # session still booting (background spawn): hold the message until the TUI is ready

    if text.strip().lower() in _EXIT_WORDS:
        ok, err = exit_session(session_id)   # no live pane: succeeds without starting anything
        log(f"{log_prefix}: exit command for {session_id} from {ip}: {'ok' if ok else err}")
        result = {"delivered": ok, "exited": ok}
        if ok:
            record_send_result(msg_id, session_id, result)
        return result

    if client and log_prefix != "upload":
        text = with_client_note(session_id, text, client)
    live = get_live_sessions().get(session_id)
    if live:
        ok = send_to_pane(live["pane"], text)
        if ok:
            log(f"{log_prefix}: delivered to {session_id} via {live['pane']} from {ip}")
            result = {"delivered": True, "via": "tmux", "pane": live["pane"]}
            record_send_result(msg_id, session_id, result)
            return result
        # fall through to resume/queue on send failure

    # No live pane: relaunch the conversation via `claude --resume` and
    # prime it with this text, so a message sent to a closed conversation
    # (stale "live" state on the client, an upload, an older client build)
    # starts it again instead of sitting in the queue until someone resumes
    # it by hand. Shares /spawn's tighter rate bucket since it starts a real
    # process; on any failure fall through to the durable queue below.
    if find_conversation_path(session_id):
        if rate_limited(ip, "spawn", limit=5, window=60):
            log(f"{log_prefix}: auto-resume rate limited for {ip}, queueing instead")
        else:
            _, err = resume_session(session_id, text)
            if not err:
                log(f"{log_prefix}: auto-resumed {session_id} for {ip}")
                result = {"delivered": True, "via": "tmux", "resumed": True}
                record_send_result(msg_id, session_id, result)
                return result
            log(f"{log_prefix}: auto-resume failed for {session_id}: {err}, queueing instead")

    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    qfile = QUEUE_DIR / f"{session_id}.jsonl"
    with open(qfile, "a") as f:
        f.write(json.dumps({"id": msg_id, "text": text, "queued_at": time.time()}) + "\n")
    log(f"{log_prefix}: queued for {session_id} from {ip} (no live pane)")
    result = {"delivered": False, "queued": True}
    record_send_result(msg_id, session_id, result)
    return result


# ---------------------------------------------------------------------------
# Attachments
#
# Never trust the client's claimed mime_type for what we tell Claude is an
# "image" -- sniff real magic bytes instead. Not a security boundary in the
# sense of blocking a malicious file (nothing on this daemon ever decodes
# or renders the bytes; Claude's own Read tool does, server-side, on
# Anthropic's infrastructure), but it keeps a mislabeled non-image from
# being confidently announced as one, and it's a cheap, well-understood
# check worth having regardless.
# ---------------------------------------------------------------------------
_IMAGE_SNIFFERS = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def sniff_image_mime(data):
    for magic, mime in _IMAGE_SNIFFERS:
        if data.startswith(magic):
            return mime
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def save_attachment(session_id, filename, claimed_mime, data):
    """Stores `data` under a server-generated id -- never the client's
    filename, which only ever becomes display metadata (sidecar JSON),
    closing off path traversal entirely regardless of what a caller sends.
    Returns (attachment_id, effective_mime) -- effective_mime is the
    sniffed type when the bytes are recognizably an image, the client's
    claimed type otherwise (there's no equivalent sniff table worth
    building for every non-image format this might ever see; those are
    opaque attachments either way, sniffing wouldn't change how they're
    handled)."""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    attachment_id = secrets.token_hex(16)
    blob_path = UPLOADS_DIR / attachment_id
    tmp_path = UPLOADS_DIR / f"{attachment_id}.tmp"
    tmp_path.write_bytes(data)
    tmp_path.rename(blob_path)  # atomic on the same filesystem -- no partial-write blob ever visible under attachment_id

    sniffed = sniff_image_mime(data)
    effective_mime = sniffed or claimed_mime
    # Display-only -- stripped of any path component and control characters,
    # capped in length. Never used to construct a filesystem path.
    safe_display_name = re.sub(r"[\x00-\x1f/\\]", "_", filename)[:200] or "file"
    meta = {
        "session_id": session_id,
        "filename": safe_display_name,
        "mime_type": effective_mime,
        "size": len(data),
        "uploaded_at": time.time(),
    }
    (UPLOADS_DIR / f"{attachment_id}.json").write_text(json.dumps(meta))
    return attachment_id, effective_mime


def prune_old_uploads():
    if not UPLOADS_DIR.is_dir():
        return
    now = time.time()
    for meta_path in UPLOADS_DIR.glob("*.json"):
        try:
            meta = json.loads(meta_path.read_text())
            if now - meta.get("uploaded_at", now) < UPLOAD_RETENTION_SEC:
                continue
        except Exception:
            pass  # unreadable metadata -- prune it and its blob too, below
        attachment_id = meta_path.stem
        (UPLOADS_DIR / attachment_id).unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Inline images in the chat. The transcript carries images as base64 blocks (pasted screenshots, a Read of a png) and
# Claude can also mention a local file. Both become a markdown image whose src is a daemon URL, so every client (web,
# Android) renders them with one rule: `![alt](/api/v1/media/<key>)` for a transcript image block, and
# `![alt](/api/v1/img?p=<abs path>)` for a local file. GIFs are served as-is (animated).
# ---------------------------------------------------------------------------
MEDIA_DIR = CONFIG_DIR / "media"
MEDIA_RETENTION_SEC = 30 * 86400
_MEDIA_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
_MEDIA_MIME = {v: k for k, v in _MEDIA_EXT.items()}
_IMG_PATH_EXTS = {"png", "jpg", "jpeg", "gif", "webp"}
_MD_IMG_RE = re.compile(r"!\[([^\]\n]*)\]\(\s*(<[^>\n]+>|[^)\s]+)(?:\s+\"[^\"\n]*\")?\s*\)")
_BARE_IMG_LINE_RE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?`?(/[^\s`]+\.(?:png|jpe?g|gif|webp))`?[ \t]*$", re.I | re.M)


def store_media_b64(b64, claimed_mime=None):
    """Decode a transcript image block once into MEDIA_DIR, keyed by a hash of the base64 text. Returns the URL or None."""
    try:
        key = __import__("hashlib").sha256(b64.encode("ascii", "ignore")).hexdigest()[:32]
        for ext in _MEDIA_MIME:
            if (MEDIA_DIR / f"{key}.{ext}").is_file():
                return f"/api/v1/media/{key}"
        data = base64.b64decode(b64, validate=False)
        mime = sniff_image_mime(data) or (claimed_mime if claimed_mime in _MEDIA_EXT else None)
        if not mime:
            return None
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = MEDIA_DIR / f"{key}.tmp"
        tmp.write_bytes(data)
        tmp.rename(MEDIA_DIR / f"{key}.{_MEDIA_EXT[mime]}")
        return f"/api/v1/media/{key}"
    except Exception:
        return None


def image_block_markdown(block):
    src = block.get("source") or {}
    if src.get("type") == "base64" and isinstance(src.get("data"), str):
        url = store_media_b64(src["data"], src.get("media_type"))
        if url:
            return f"![image]({url})"
    elif src.get("type") == "url" and isinstance(src.get("url"), str) and src["url"].startswith("https://"):
        return f"![image]({src['url']})"
    return "[image]"


def local_image_allowed(path_str):
    """Resolved Path if this is a servable local image (absolute, image extension, under $HOME or /tmp, no hidden
    path component, real image bytes, <= MAX_UPLOAD_BYTES), else None."""
    try:
        if not path_str.startswith("/") or "\x00" in path_str:
            return None
        p = Path(path_str).resolve()
        if p.suffix.lower().lstrip(".") not in _IMG_PATH_EXTS or not p.is_file():
            return None
        home = Path.home().resolve()
        parts = None
        if p == home or home in p.parents:
            parts = p.relative_to(home).parts
        elif Path("/tmp") in p.parents:
            parts = p.relative_to("/tmp").parts
        if parts is None or any(x.startswith(".") for x in parts):
            return None
        if p.stat().st_size > MAX_UPLOAD_BYTES:
            return None
        with open(p, "rb") as f:
            if not sniff_image_mime(f.read(16)):
                return None
        return p
    except Exception:
        return None


_ATTACHED_IMG_RE = re.compile(r"^\[image attached: [^\]\n]*?/uploads/([0-9a-f]{32})\b[^\]\n]*\]", re.M)   # the user's own text may follow the bracket on the same line


def _attached_sub(m):
    f = UPLOADS_DIR / m.group(1)
    try:
        with open(f, "rb") as fh:
            if not sniff_image_mime(fh.read(16)):
                return m.group(0)
    except OSError:
        return m.group(0)
    return m.group(0) + f"\n![image](/api/v1/upload-img/{m.group(1)})\n"


def embed_local_images(text):
    """Turn markdown images / bare image-path lines that point at real local files into daemon-served images."""
    if "/" not in text or ("![" not in text and "." not in text):
        return text
    text = _ATTACHED_IMG_RE.sub(_attached_sub, text)

    def md_sub(m):
        alt, src = m.group(1), m.group(2).strip("<>")
        if src.startswith(("/api/v1/", "https://")):
            return m.group(0)
        if src.startswith("file://"):
            src = urllib.parse.unquote(src[7:])
        if local_image_allowed(src):
            return f"![{alt}](/api/v1/img?p={urllib.parse.quote(src, safe='/')})"
        return m.group(0)

    def bare_sub(m):
        if local_image_allowed(m.group(1)):
            return m.group(0) + f"\n![{Path(m.group(1)).name}](/api/v1/img?p={urllib.parse.quote(m.group(1), safe='/')})"
        return m.group(0)

    # fenced code is left alone
    parts = text.split("```")
    for i in range(0, len(parts), 2):
        parts[i] = _BARE_IMG_LINE_RE.sub(bare_sub, _MD_IMG_RE.sub(md_sub, parts[i]))
    return "```".join(parts)


def prune_old_media():
    if not MEDIA_DIR.is_dir():
        return
    now = time.time()
    for f in MEDIA_DIR.iterdir():
        try:
            if now - f.stat().st_mtime > MEDIA_RETENTION_SEC:
                f.unlink()
        except OSError:
            pass


SPAWN_SESSION_PREFIX = "rss-agent"
CLAUDE_BIN = str(HOME / ".local" / "bin" / "claude")

# Shared with ~/bin/peer-agent.py, which has its own tmux-spawning actions -
# one toggle for "does a freshly-spawned Claude Code session become a visible
# Hyprland window or stay a headless tmux session" regardless of which of the
# two daemons actually did the spawning. See that file's copy of these three
# functions (and ~/.config/peer-agent/peer-agent.md §9) for the full rationale;
# kept as a plain duplicate rather than a shared import - the two daemons
# don't share a module path and this is ~60 lines, not worth the coupling.
DISPLAY_CONFIG_FILE = HOME / ".config/peer-agent/spawn-display.json"


def _load_display_config():
    try:
        cfg = json.loads(DISPLAY_CONFIG_FILE.read_text())
    except (OSError, ValueError):
        return {"mode": "background"}
    return cfg if isinstance(cfg, dict) else {"mode": "background"}


def _hyprctl_env():
    """claude-agents.service is a systemd --user unit that starts before
    Hyprland's exec-once `systemctl --user import-environment
    HYPRLAND_INSTANCE_SIGNATURE` line runs, so it never inherits that var -
    same failure class as claude-usage.service. Auto-discover it instead."""
    env = dict(os.environ)
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        runtime_dir = env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        try:
            sigs = [p.name for p in (Path(runtime_dir) / "hypr").iterdir() if p.is_dir()]
        except OSError:
            sigs = []
        if len(sigs) == 1:
            env["HYPRLAND_INSTANCE_SIGNATURE"] = sigs[0]
    return env


def _maybe_open_display_window(tmux_session):
    """Best-effort: attach a Hyprland window to a just-created tmux session
    instead of leaving it invisible in the background. Never raises and
    never affects the caller's success/failure result - a host with no
    Hyprland session simply has no spawn-display.json, stays in
    "background" mode by default, and never reaches the subprocess call."""
    display_cfg = _load_display_config()
    if display_cfg.get("mode", "background") != "window":
        return
    monitor = display_cfg.get("monitor")
    # "empty" (Hyprland's own selector) picks the globally-lowest workspace
    # with zero windows, with NO regard to which monitor it's already bound
    # to - confirmed live 2026-09-22: a second spawn right after a first
    # landed on workspace "1" on eDP-1 (the laptop screen) instead of the
    # configured monitor, because "1" already existed there and the monitor
    # rule doesn't relocate an existing workspace. A never-before-used
    # workspace id has no prior binding, so `monitor` always applies cleanly.
    #
    # A *named* (`name:...`) workspace with no explicit numeric id also
    # satisfies that, but Hyprland then auto-assigns it a NEGATIVE internal
    # id - the same sign convention it uses for real `special:` scratchpad
    # workspaces - so the quickshell bar's own workspace indicator, which
    # filters `ws.id > 0` specifically to hide scratchpads
    # (~/.config/quickshell/bar/Workspaces.qml), silently hides these too.
    # Confirmed live 2026-09-22. A plain positive numeric id avoids both
    # problems: derived from a hash of the session name so it's effectively
    # unique per spawn without needing to query existing workspaces first.
    workspace_cfg = display_cfg.get("workspace")
    if workspace_cfg:
        workspace = workspace_cfg.format(session=tmux_session, title=tmux_session)
    else:
        workspace = str(20000 + zlib.crc32(tmux_session.encode()) % 70000)
    template = display_cfg.get(
        "terminal_cmd",
        "alacritty --title '{title}' -e tmux attach-session -t '{session}'",
    )
    rule = f"workspace {workspace}" + (f";monitor {monitor}" if monitor else "")
    exec_str = f"[{rule}] {template.format(session=tmux_session, title=tmux_session)}"
    lua = 'hl.dispatch(hl.dsp.exec_cmd("%s"))' % (
        exec_str.replace("\\", "\\\\").replace('"', '\\"'))
    try:
        subprocess.run(
            ["hyprctl", "eval", lua],
            env=_hyprctl_env(),
            cwd=str(HOME),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
    except Exception as e:
        log(f"WARN tmux session={tmux_session} could not open display window: {e}")


# session_id -> Event set once a background-started session has its first message typed in (or gave up).
# deliver_text_to_conversation waits on it, so a message sent while the TUI is still booting is not lost.
PENDING_SPAWNS = {}


def spawn_session(dir_key, initial_text, background=False):
    """Starts a brand-new tmux+claude session with a caller-known session id,
    primes it with the first message, and waits until the transcript file
    exists so the caller's very next /stream call is guaranteed to find it.

    Unlike the existing live-scan discovery (5s-interval, heuristic for a
    bare spawn with no --session-id), this passes --session-id explicitly -
    the same "exact" high-confidence path scan_live_sessions() already
    prefers, just without waiting up to 5s for the next scan tick to notice
    it. Returns (session_id, error) - error is None on success.
    """
    if dir_key not in ACCOUNT_DIRS:
        return None, f"unknown account {dir_key!r}"

    session_id = str(uuid_mod.uuid4())
    tmux_session = f"{SPAWN_SESSION_PREFIX}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    config_dir = str(ACCOUNT_DIRS[dir_key])

    argv = [
        "tmux", "new-session", "-d", "-s", tmux_session,
        "-e", f"CLAUDE_CONFIG_DIR={config_dir}",
        "--",
        CLAUDE_BIN, "--dangerously-skip-permissions", "--session-id", session_id,
    ]
    try:
        subprocess.run(argv, check=True, capture_output=True, timeout=10)
    except Exception as e:
        log(f"spawn: tmux new-session failed: {e}")
        return None, "failed to start session"

    _maybe_open_display_window(tmux_session)

    if background:
        # Return the id as soon as the tmux session exists; booting the TUI, priming the first message and waiting for
        # the transcript continue here in a thread. The client opens the chat straight away and its poll picks the
        # transcript up when it appears.
        ev = threading.Event()
        PENDING_SPAWNS[session_id] = ev

        def _finish():
            try:
                spawn_session_finish(session_id, tmux_session, initial_text)
            except Exception as e:
                log(f"spawn: background finish for {session_id} failed: {e}")
            finally:
                ev.set()
                PENDING_SPAWNS.pop(session_id, None)
        threading.Thread(target=_finish, daemon=True, name=f"spawn-{session_id[:8]}").start()
        return session_id, None
    return spawn_session_finish(session_id, tmux_session, initial_text)


def spawn_session_finish(session_id, tmux_session, initial_text):
    # The TUI needs a moment to finish drawing before it can accept
    # keystrokes - same fixed-delay approach send_to_pane's callers already
    # rely on elsewhere in this file, there being no readiness signal to
    # poll for that doesn't itself risk racing the first real prompt.
    # Wait for the real input box even with no first message: the web client lets the user type into the new chat at once,
    # and a /send that lands while the TUI is still booting is typed into nothing (blank chat, no reply).
    wait_for_prompt_ready(f"{tmux_session}:0.0", timeout=30)

    if not initial_text:
        # Empty session: nothing to prime, and Claude Code writes no
        # transcript until the first real message, so there is nothing to
        # wait for either. The id is already live via --session-id.
        return session_id, None

    if not send_to_pane(f"{tmux_session}:0.0", initial_text):
        log(f"spawn: initial send to {tmux_session} failed")
        return None, "session started but initial message failed to send"

    # Block until the transcript file actually exists, so the caller's
    # first /stream call (which 404s on a missing file, it doesn't wait for
    # one to appear) doesn't race a Claude Code process that is still
    # booting or mid-first-response.
    deadline = time.time() + 15
    while time.time() < deadline:
        path = PROJECTS_DIR_glob_by_id(session_id)
        # The file appears with only metadata lines first, and
        # list_conversations() hides a transcript with no user/assistant
        # line yet -- wait for a real message so the phone's very next
        # list sync includes this session.
        if path and scan_transcript_stats(path)[3] > 0:
            return session_id, None
        time.sleep(0.5)
    log(f"spawn: transcript for {session_id} never appeared within 15s")
    return session_id, None  # still return it - the session is real, just slow to write its first line


def cwd_of_transcript(path):
    """Best-effort real working directory a transcript's session was
    started in, read straight from its own per-line "cwd" field (present
    on every user/assistant message) -- the authoritative source, not a
    guess decoded from the project directory's own name, which lossily
    replaces every "/" with "-" and so can't be safely inverted for a
    real path that itself contains a literal "-". Falls back to $HOME if
    no line carries one (e.g. a stub transcript with only summary/system
    lines -- see list_conversations' real_messages==0 filter, which
    should already keep those out of the archive view, but this is a
    harmless fallback regardless)."""
    try:
        with open(path, "r", errors="ignore") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                cwd = d.get("cwd")
                if cwd:
                    return cwd
    except Exception:
        pass
    return str(HOME)


# Serializes concurrent /resume calls for the same session_id -- without
# this, two sends landing in the outbox drain close together for the same
# closed conversation could each see "not live yet" and both spawn a
# `claude --resume <id>` tmux session, which corrupts the transcript (two
# processes writing the same jsonl). Keyed by session_id, created lazily;
# never removed once created (bounded by the number of distinct
# conversations ever resumed in this daemon's lifetime, not worth
# cleaning up).
_resume_locks = defaultdict(threading.Lock)
_resume_locks_guard = threading.Lock()


def _resume_lock_for(session_id):
    with _resume_locks_guard:
        return _resume_locks[session_id]

_MENU_OPT_RE = re.compile(r"^\s*[❯>]?\s*(\d+)\.\s+(.*\S)")
# (screen substring, option-label regex to choose or None for plain Enter)
_STARTUP_PROMPTS = [
    ("Resume this conversation?", r"^resume$"),                           # stale/huge-conversation usage warning
    ("How would you like to continue", r"full session|as-is|original"),   # large-session resume chooser
    ("Resume from summary", r"full session|as-is|original"),
    ("trust the files in this folder", r"^yes"),
    ("Do you trust", r"^yes"),
    ("Bypass Permissions mode", r"yes, i accept|^yes"),
    ("Press Enter to continue", None),
    ("Press enter to continue", None),
]


def wait_for_prompt_ready(pane_target, timeout=60.0):
    """Polls a freshly launched claude pane until its normal input box is
    showing, auto-answering known startup dialogs on the way (resume
    chooser, folder trust, bypass-permissions warning, "press Enter").
    Replaces a blind sleep: text typed into one of those dialogs is lost or
    answers it wrongly. Returns True when ready, False on timeout (callers
    then fall back to sending anyway, i.e. the old behaviour)."""
    deadline = time.time() + timeout
    stable = 0
    handled = {}
    while time.time() < deadline:
        # Only the bottom of the pane: a dismissed dialog can linger in scrollback.
        screen = "\n".join(_pane_text(pane_target).rstrip("\n").split("\n")[-14:])
        low = screen.lower()
        dialog = None
        for marker, pick in _STARTUP_PROMPTS:
            if marker.lower() in low:
                dialog = (marker, pick)
                break
        menu = any(_MENU_OPT_RE.match(l) and l.strip()[:1] in ("❯", ">") for l in screen.split("\n"))
        if dialog or menu or "Esc to cancel" in screen or "Enter to confirm" in screen:
            stable = 0
            key = dialog[0] if dialog else "menu"
            if dialog is None:
                # Unknown dialog: never guess an answer, just keep waiting.
                if not handled.get(key):
                    handled[key] = 1
                    log(f"wait_for_prompt_ready({pane_target}): unknown dialog on screen, not answering")
            elif handled.get(key, 0) < 3:   # don't hammer a dialog we can't dismiss
                handled[key] = handled.get(key, 0) + 1
                pick = dialog[1]
                try:
                    num = None
                    if pick:
                        for l in screen.split("\n"):
                            m = _MENU_OPT_RE.match(l)
                            if m and re.search(pick, m.group(2), re.I):
                                num = m.group(1)
                                break
                    log(f"startup prompt on {pane_target}: {key!r} -> {num or 'Enter'}")
                    if num:
                        _tmux_keys(pane_target, num)
                        time.sleep(0.3)
                    _tmux_keys(pane_target, "Enter")
                except Exception as e:
                    log(f"wait_for_prompt_ready({pane_target}): answering {key!r} failed: {e}")
            time.sleep(1.0)
            continue
        if _pane_input_box_text(pane_target) is not None:
            stable += 1
            if stable >= 2:       # input box seen on two consecutive polls: TUI done drawing/replaying
                return True
        else:
            stable = 0
        time.sleep(0.5)
    log(f"wait_for_prompt_ready({pane_target}): timed out after {timeout}s")
    return False


def resume_session(session_id, initial_text):
    """Relaunches a closed (no live tmux pane) conversation via `claude
    --resume <session_id>` in a fresh tmux session, run from the same cwd
    and account the conversation originally used, then primes it with
    `initial_text` -- the archive view's equivalent of spawn_session for a
    brand-new conversation. Returns (session_id, error); error is None on
    success. Safe to call even if another /resume call for the same
    session_id is racing this one -- see _resume_lock_for. initial_text=None
    just relaunches without typing anything (used by restore)."""
    lock = _resume_lock_for(session_id)
    with lock:
        # Re-check live status under the lock: either a racing /resume call
        # just finished spawning this same session, or an unrelated tmux
        # pane resumed it manually in the few seconds since the caller's
        # own live-status check -- either way, deliver into the real pane
        # instead of spawning a second process against the same session id.
        live = get_live_sessions().get(session_id)
        if live:
            if initial_text is None:
                return session_id, None
            ok = send_to_pane(live["pane"], initial_text)
            if ok:
                return session_id, None
            return None, "session is live but delivering to its pane failed"

        path = find_conversation_path(session_id)
        if not path:
            return None, "conversation not found"
        meta = conversation_meta(path)
        dir_key = meta.get("account")
        if dir_key not in ACCOUNT_DIRS:
            dir_key = "claude"
        config_dir = str(ACCOUNT_DIRS[dir_key])
        cwd = cwd_of_transcript(path)
        if not Path(cwd).is_dir():
            cwd = str(HOME)

        tmux_session = f"{SPAWN_SESSION_PREFIX}-resume-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        argv = [
            "tmux", "new-session", "-d", "-s", tmux_session,
            "-c", cwd,
            "-e", f"CLAUDE_CONFIG_DIR={config_dir}",
            "--",
            CLAUDE_BIN, "--dangerously-skip-permissions", "--resume", session_id,
        ]
        try:
            subprocess.run(argv, check=True, capture_output=True, timeout=10)
        except Exception as e:
            log(f"resume: tmux new-session failed for {session_id}: {e}")
            return None, "failed to start session"

        _maybe_open_display_window(tmux_session)

        # claude --resume has strictly more to do before its first prompt
        # is interactive than a brand-new session does (load + replay the
        # whole prior transcript) -- spawn_session's 2s undershoots this
        # for anything but a short conversation.
        if initial_text is None:
            return session_id, None
        wait_for_prompt_ready(f"{tmux_session}:0.0")

        if not send_to_pane(f"{tmux_session}:0.0", initial_text):
            log(f"resume: initial send to {tmux_session} failed for {session_id}")
            return None, "session resumed but initial message failed to send"

        return session_id, None

_SHELL_NAMES = {"bash", "zsh", "sh", "fish", "dash", "ksh", "tcsh", "nu"}


def exit_session(session_id):
    """Types /exit into the conversation's live pane and returns as soon as
    it is sent; a background thread then waits (a long conversation can take
    a minute to quit) and closes the shell the pane was left in -- a
    hand-started `claude` sits in a shell that would otherwise hang around
    forever; daemon-spawned panes have no shell and vanish on their own.
    Returns (ok, error)."""
    live = get_live_sessions().get(session_id)
    if not live:
        mark_exited(session_id)
        return True, None   # already exited: nothing to do, caller still closes its window
    pane = live["pane"]
    if not send_to_pane(pane, "/exit"):
        return False, "failed to send /exit"
    mark_exited(session_id)
    threading.Thread(target=_close_shell_after_exit, args=(session_id, pane), daemon=True, name="ExitSession").start()
    return True, None


def _close_shell_after_exit(session_id, pane):
    def cur_cmd():
        try:
            r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#{pane_current_command}"],
                               capture_output=True, text=True, timeout=5)
            # a missing pane still returns 0, with empty output
            return (r.stdout.strip() or None) if r.returncode == 0 else None   # None: pane gone
        except Exception:
            return None

    deadline = time.time() + 120
    while time.time() < deadline:
        cmd = cur_cmd()
        if cmd is None:
            return                     # pane (and its tmux session) closed itself
        if cmd in _SHELL_NAMES:
            try:
                _tmux_keys(pane, "C-u")
                _tmux_keys(pane, "exit", "Enter")
                log(f"exit_session: {session_id} exited, shell in {pane} closed")
            except Exception as e:
                log(f"exit_session({pane}): closing shell failed: {e}")
            return
        time.sleep(0.5)
    log(f"exit_session: {session_id} still running in {pane} 120s after /exit, leaving it")


_restore_lock = threading.Lock()
RESTORE_BACKUP_DIR = HOME / ".cache" / "claude-agents" / "restore-backups"


def _line_is_clean_boundary(d):
    """True if a transcript can safely END right after this entry: a user
    prompt (not a tool_result) or an assistant turn with no tool_use --
    anything else leaves a dangling tool_use/tool_result pair that
    `claude --resume` rejects."""
    t = d.get("type")
    content = (d.get("message") or {}).get("content")
    blocks = content if isinstance(content, list) else []
    kinds = {b.get("type") for b in blocks if isinstance(b, dict)}
    if t == "user":
        return "tool_result" not in kinds
    if t == "assistant":
        return "tool_use" not in kinds
    return False


def truncate_transcript_after(path, line_no):
    """Conversation-only restore: cuts the jsonl right after message line
    `line_no` (0-based, same numbering as parse_transcript_line), backing
    the full original up first. Never touches any code/files. Walks back
    to the nearest clean boundary if that line sits mid tool exchange.
    Returns (kept_line, error)."""
    offsets = []  # (byte_end, parsed-or-None) per line
    with open(path, "rb") as f:
        pos = 0
        for raw in f:
            pos += len(raw)
            try:
                d = json.loads(raw)
            except Exception:
                d = None
            offsets.append((pos, d))
    if line_no < 0 or line_no >= len(offsets):
        return None, "line out of range"
    first = offsets[line_no][1]
    if not first or first.get("type") not in ("user", "assistant"):
        return None, "not a message line"
    keep = line_no
    while keep >= 0:
        d = offsets[keep][1]
        if d and _line_is_clean_boundary(d):
            break
        keep -= 1
    if keep < 0:
        return None, "no safe restore point at or before that message"
    if keep == len(offsets) - 1:
        return keep, None  # already the end -- nothing to cut
    RESTORE_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup = RESTORE_BACKUP_DIR / f"{Path(path).stem}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.jsonl"
    shutil.copy2(path, backup)
    os.truncate(path, offsets[keep][0])
    log(f"restore: truncated {path} after line {keep} (requested {line_no}); backup {backup}")
    return keep, None


def restore_conversation(session_id, line_no):
    """Offline-only conversation restore (never code) for a session with NO
    live pane: cuts the transcript. A live session is rewound through its
    own TUI instead (rewind_start/rewind_choose) -- that needs no restart.
    Tapping a user prompt restores to the point BEFORE it (what the CLI's
    /rewind does); tapping an assistant reply keeps everything through it."""
    path = find_conversation_path(session_id)
    if not path:
        return None, "conversation not found"
    if get_live_sessions().get(session_id):
        return None, "session is live - use rewind"
    try:
        with open(path, "rb") as f:
            raw_lines = f.readlines()
        if 0 <= line_no < len(raw_lines) and _is_real_prompt_raw(raw_lines[line_no]):
            line_no -= 1
    except OSError:
        return None, "unreadable"
    return truncate_transcript_after(path, line_no)


# ---------------------------------------------------------------------------
# Transcript branch index + live rewind
#
# The CLI's /rewind does NOT touch the transcript file: the abandoned
# messages stay in it and the next prompt just branches off an older
# parentUuid. So the app must hide them itself. "Dead" lines = descendants
# of (a) a prompt we rewound away from (recorded in REWIND_MARKS, needed
# because before the next prompt nothing in the file shows the rewind yet)
# or (b) a real prompt that is a sibling branch off the active chain (a
# rewind done directly in the CLI). Only real PROMPTS root a dead branch --
# parallel tool results are also off-chain siblings but are legitimate.
# ---------------------------------------------------------------------------

REWIND_MARKS_FILE = HOME / ".cache" / "claude-agents" / "rewinds.json"
_marks_lock = threading.Lock()
_rewind_version = defaultdict(int)  # session_id -> bumps whenever its dead set may change
_UUID_RE = re.compile(rb'"uuid":"([0-9a-f-]{36})"')
_PARENT_RE = re.compile(rb'"parentUuid":"([0-9a-f-]{36})"')
_TYPE_RE = re.compile(rb'"type":"([a-z-]+)"')
_chain_cache = {}
_chain_lock = threading.Lock()


def _is_real_prompt_raw(raw):
    m = _TYPE_RE.search(raw)
    return bool(m and m.group(1) == b"user" and b'"tool_result"' not in raw
                and b'"isMeta":true' not in raw and b'"isSidechain":true' not in raw)


def _load_marks():
    try:
        return json.loads(REWIND_MARKS_FILE.read_text())
    except Exception:
        return {}


def _add_mark(session_id, uuid):
    with _marks_lock:
        marks = _load_marks()
        marks.setdefault(session_id, [])
        if uuid not in marks[session_id]:
            marks[session_id].append(uuid)
        REWIND_MARKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = REWIND_MARKS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(marks))
        os.replace(tmp, REWIND_MARKS_FILE)
        _rewind_version[session_id] += 1


def _chain_index(path):
    """Incrementally maintained {uuid: (parent, line)} for one transcript,
    regex-scanned (no json parse) and only over newly appended bytes."""
    key = str(path)
    with _chain_lock:
        st = path.stat()
        c = _chain_cache.get(key)
        if c is None or st.st_size < c["off"]:
            c = {"off": 0, "line": 0, "nodes": {}, "prompts": {}, "leaf": None, "dead_key": None, "dead": set()}
            _chain_cache[key] = c
        if st.st_size > c["off"]:
            with open(path, "rb") as f:
                f.seek(c["off"])
                data = f.read()
            end = data.rfind(b"\n") + 1
            for raw in data[:end].split(b"\n")[:-1] if end else []:
                ln = c["line"]
                c["line"] += 1
                if not raw or b'"isSidechain":true' in raw:
                    continue
                us = _UUID_RE.findall(raw)
                if not us:
                    continue
                u = us[-1].decode()
                pm = _PARENT_RE.search(raw)
                c["nodes"][u] = (pm.group(1).decode() if pm else None, ln)
                c["leaf"] = u
                if _is_real_prompt_raw(raw):
                    c["prompts"][u] = ln
            c["off"] += end
        return c


def transcript_dead_lines(path, session_id):
    """Set of transcript line numbers on abandoned (rewound-away) branches."""
    try:
        c = _chain_index(path)
    except OSError:
        return set()
    marks = tuple(_load_marks().get(session_id, ()))
    with _chain_lock:
        key = (c["off"], marks)
        if c["dead_key"] == key:
            return c["dead"]
        nodes = c["nodes"]
        chain = set()
        u = c["leaf"]
        while u and u in nodes and u not in chain:
            chain.add(u)
            u = nodes[u][0]
        roots = {m for m in marks if m in nodes}
        for u in c["prompts"]:
            if u not in chain and nodes[u][0] in chain:
                roots.add(u)
        dead = set()
        if roots:
            kids = defaultdict(list)
            for u, (par, _) in nodes.items():
                kids[par].append(u)
            stack = list(roots)
            seen = set()
            while stack:
                u = stack.pop()
                if u in seen:
                    continue
                seen.add(u)
                dead.add(nodes[u][1])
                stack.extend(kids.get(u, ()))
        c["dead_key"], c["dead"] = key, dead
        return dead


def active_prompts(path, session_id):
    """[(line, uuid, text, ts)] of real user prompts on the active branch,
    in order -- the list the TUI's rewind picker shows."""
    dead = transcript_dead_lines(path, session_id)
    c = _chain_index(path)
    wanted = {ln for ln in c["prompts"].values() if ln not in dead}
    out = []
    with open(path, "r", errors="ignore") as f:
        for i, line in enumerate(f):
            if i not in wanted:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            content = (d.get("message") or {}).get("content")
            if isinstance(content, list):
                content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
            if isinstance(content, str) and content.strip():
                out.append((i, d.get("uuid"), content, d.get("timestamp")))
    return out


_CLIENT_NOTE_RE = re.compile(r"^\[client:[^\]]*\]\s*")


def _strip_client_note(t):
    return _CLIENT_NOTE_RE.sub("", t or "")


def _norm(t):
    return " ".join((t or "").split())


REWIND_PICKER_MARK = "Restore the code and/or conversation to the point before"
REWIND_CONFIRM_MARK = "estore to the point before you sent this message"  # "Confirm you want to restore..." (old TUI) and "Restore to the point..." (new)
_OPTION_RE = re.compile(r"^\s*[❯↓↑]?\s*(\d+)\.\s+(.*?)\s*$")
_AGE_RE = re.compile(r"\((\d+)([smhd]) ago\)")
_REWIND_DESC = {
    "Restore code and conversation": "Rewind both the chat and the files Claude edited",
    "Restore conversation": "Rewind the chat only - files stay as they are",
    "Restore code": "Revert files only - the chat stays as it is",
    "Summarize from here": "Compact this message and everything after it into a summary",
    "Summarize up to here": "Compact everything before this message into a summary",
}
_rewind_pending = {}  # session_id -> dict
_rewind_lock = threading.Lock()
REWIND_TTL = 300


def _on_rewind_screen(screen):
    return REWIND_PICKER_MARK in screen or REWIND_CONFIRM_MARK in screen


def _rewind_abort(pane):
    """Back out of the rewind UI -- ONLY while a rewind screen is actually up
    (a stray Esc Esc on an idle prompt would open it)."""
    for _ in range(4):
        if not _on_rewind_screen(_pane_text(pane)):
            return
        _tmux_keys(pane, "Escape")
        time.sleep(0.4)


def _parse_confirm(screen):
    lines = screen.split("\n")
    try:
        i = next(k for k, l in enumerate(lines) if REWIND_CONFIRM_MARK in l)
    except StopIteration:
        return None
    quoted, info, options, age = [], [], [], None
    for l in lines[i + 1:]:
        t = l.strip()
        if not t:
            continue
        mo = _OPTION_RE.match(l)
        if mo:
            options.append((int(mo.group(1)), mo.group(2)))
        elif t.startswith("│"):
            body = t.lstrip("│").strip()
            ma = _AGE_RE.fullmatch(body)
            if ma:
                age = int(ma.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[ma.group(2)]
                gran = {"s": 1, "m": 60, "h": 3600, "d": 86400}[ma.group(2)]
                age = (age, gran)
            else:
                quoted.append(body)
        elif t.startswith("⚠") or t.startswith("Esc") or t.startswith("Enter"):
            continue
        elif not options:
            info.append(t)
    return {"quoted": _norm(" ".join(quoted)), "age": age, "info": info, "options": options}


def _rewind_check_status(session_id, live):
    if not live:
        return "session not live"
    if live.get("status") not in (None, "idle"):
        return f"session is {live.get('status')} - wait until it is idle"
    return None


def rewind_start(session_id, line_no):
    """Open the live TUI's own rewind UI at the prompt for `line_no`, stop on
    its confirm screen and return its options as a question-shaped dict.
    Aborts (leaving the TUI as it was) if anything looks unexpected.
    Returns (question, error)."""
    path = find_conversation_path(session_id)
    live = get_live_sessions().get(session_id)
    if not path:
        return None, "conversation not found"
    err = _rewind_check_status(session_id, live)
    if err:
        return None, err
    pane = live["pane"]
    with _rewind_lock:
        pend = _rewind_pending.get(session_id)
        if pend and time.time() - pend["created"] < REWIND_TTL:
            return None, "a rewind is already open for this session"
        thaw_pane_if_frozen(pane)
        if find_pending_question(path):
            return None, "answer the pending question first"
        prompts = active_prompts(path, session_id)
        idx = next((k for k, p in enumerate(prompts) if p[0] == line_no), None)
        if idx is None:
            idx = next((k for k, p in enumerate(prompts) if p[0] > line_no), None)
        if idx is None:
            return None, "nothing to rewind after this message"
        target = prompts[idx]
        ups = len(prompts) - idx  # (current) -> last prompt is 1 Up
        want = _norm(target[2])
        screen = _pane_text(pane)
        if _on_rewind_screen(screen) or "to interrupt" in screen:
            return None, "session is busy or already showing a menu"
        box = _input_box_all_text(pane)
        if box is None:
            return None, "can't read the input box"
        if box and not clear_input_box(pane):
            # whatever was typed is discarded on purpose: restoring wins over an unsent draft
            log(f"rewind_start: clear failed, pane tail: {_pane_text(pane).rstrip().splitlines()[-6:]!r}")
            return None, "couldn't clear the input box (the session may be frozen or not reading input - unfreeze it or clear the draft, then retry)"
        opened = False
        try:
            _tmux_keys(pane, "Escape")
            time.sleep(0.25)
            _tmux_keys(pane, "Escape")
            for _ in range(15):
                time.sleep(0.2)
                screen = _pane_text(pane)
                if REWIND_PICKER_MARK in screen:
                    opened = True
                    break
            if not opened:
                return None, "rewind menu didn't open as expected - aborted"
            def _cursor_text():
                scr = _pane_text(pane)
                cur = next((l for l in scr.split("\n") if l.strip().startswith("\u276f")), "")
                return _strip_client_note(_norm(cur.strip().lstrip("\u276f")))
            want_k = _strip_client_note(want)
            n = min(len(want_k), 25)

            def _cursor_matches():
                ct = _cursor_text()
                return bool(ct) and bool(n) and want_k[:n] == ct[:n]
            # Walk Up one prompt at a time, checking the cursor each step, rather than
            # trusting a blind count: queued / injected prompts can make our count and
            # the TUI's list disagree. Prefer the expected step; accept a nearby match.
            matches = []
            step = 0
            while step < ups + 3:
                _tmux_keys(pane, "Up")
                step += 1
                time.sleep(0.15)
                if _cursor_matches():
                    matches.append(step)
                    if step == ups:
                        break
            if not matches:
                _rewind_abort(pane)
                return None, "couldn't find that message in the rewind menu - aborted"
            found = min(matches, key=lambda m: (abs(m - ups), m))
            if found != ups:
                log(f"rewind_start: cursor matched at step {found}, expected {ups} (prompt-list drift)")
            for _ in range(step - found):
                _tmux_keys(pane, "Down")
                time.sleep(0.15)
            if not _cursor_matches():
                _rewind_abort(pane)
                return None, "picker cursor isn't on the expected message - aborted"
            _tmux_keys(pane, "Enter")
            parsed = None
            for _ in range(15):
                time.sleep(0.2)
                parsed = _parse_confirm(_pane_text(pane))
                if parsed and parsed["options"]:
                    break
            if not parsed or not parsed["options"]:
                _rewind_abort(pane)
                return None, "confirm screen didn't appear as expected - aborted"
            q = _strip_client_note(parsed["quoted"])
            m = min(len(want_k), len(q), 40)
            if m == 0 or want_k[:m] != q[:m]:
                _rewind_abort(pane)
                return None, "TUI is on a different message than expected - aborted"
            if parsed["age"] and target[3]:
                try:
                    ts = datetime.fromisoformat(target[3].replace("Z", "+00:00")).timestamp()
                    shown, gran = parsed["age"]
                    if abs((time.time() - ts) - shown) > max(gran * 1.5, 45):
                        _rewind_abort(pane)
                        return None, "message age doesn't match - aborted"
                except ValueError:
                    pass
        except Exception as e:
            log(f"rewind_start({pane}) failed: {e}")
            _rewind_abort(pane)
            return None, "tmux failed"
        opts = [(n_, lab) for n_, lab in parsed["options"] if not lab.lower().startswith("never mind")]
        rid = "rewind:" + secrets.token_hex(6)
        question = {
            "id": rid,
            "kind": "rewind",
            "target_line": target[0],
            "questions": [{
                "header": "Rewind",
                "question": "Restore to the point before you sent:\n\u201c" + (target[2].strip()[:300]) + "\u201d\n" + "\n".join(parsed["info"]),
                "multi": False,
                "options": [{"label": lab.split(":")[0], "description": _REWIND_DESC.get(lab.split(":")[0], "")} for _, lab in opts],
            }],
        }
        _rewind_pending[session_id] = {
            "id": rid, "pane": pane, "created": time.time(), "question": question,
            "numbers": [n_ for n_, _ in opts], "labels": [lab for _, lab in opts],
            "quoted": parsed["quoted"], "uuid": target[1],
        }
        _rewind_version[session_id] += 1
        return question, None


def rewind_pending_question(session_id):
    with _rewind_lock:
        p = _rewind_pending.get(session_id)
        if p and time.time() - p["created"] < REWIND_TTL:
            return p["question"]
    return None


def rewind_cancel(session_id, rid=None):
    with _rewind_lock:
        p = _rewind_pending.get(session_id)
        if not p or (rid and p["id"] != rid):
            return False
        _rewind_abort(p["pane"])
        del _rewind_pending[session_id]
        _rewind_version[session_id] += 1
        return True


def rewind_expire_stale():
    for sid in list(_rewind_pending):
        p = _rewind_pending.get(sid)
        if p and time.time() - p["created"] >= REWIND_TTL:
            rewind_cancel(sid, p["id"])


def rewind_choose(session_id, rid, choice):
    """`choice` = 1-based index into the options the app was shown.
    Verifies the TUI is still on the same confirm screen first."""
    with _rewind_lock:
        p = _rewind_pending.get(session_id)
        if not p or p["id"] != rid:
            return False, "no matching rewind"
        pane = p["pane"]
        if not isinstance(choice, int) or not 1 <= choice <= len(p["numbers"]):
            return False, "bad choice"
        parsed = _parse_confirm(_pane_text(pane))
        if not parsed or parsed["quoted"] != p["quoted"] or \
                [n for n, l in parsed["options"] if not l.lower().startswith("never mind")] != p["numbers"]:
            del _rewind_pending[session_id]
            _rewind_version[session_id] += 1
            return False, "screen changed since the question was shown - nothing was done"
        num, label = p["numbers"][choice - 1], p["labels"][choice - 1]
        try:
            _tmux_keys(pane, str(num))
            done = False
            # Summarizing makes a model call and can take a while.
            polls = 480 if label.lower().startswith("summarize") else 40
            for i in range(polls):
                time.sleep(0.25)
                screen = _pane_text(pane)
                if REWIND_CONFIRM_MARK not in screen:
                    done = True
                    break
                if i == 6:
                    # "add context (optional)" rows need an explicit Enter
                    cur = next((l for l in screen.split("\n") if l.strip().startswith("❯")), "")
                    if _OPTION_RE.match(cur) and cur.strip().lstrip("❯").strip().startswith(f"{num}."):
                        _tmux_keys(pane, "Enter")
            if not done:
                _rewind_abort(pane)
                del _rewind_pending[session_id]
                _rewind_version[session_id] += 1
                return False, "TUI didn't accept the choice - aborted"
        except Exception as e:
            log(f"rewind_choose({pane}) failed: {e}")
            _rewind_abort(pane)
            del _rewind_pending[session_id]
            return False, "tmux failed"
        # The TUI drops the rewound prompt back into the input box; we required
        # the box to be empty before opening the rewind, so whatever is there
        # now is that prompt. Left in place, the app's next send would be
        # typed on top of it and the two would merge.
        try:
            if not clear_input_box(pane):
                log(f"rewind_choose({pane}): couldn't confirm the input box was cleared")
        except Exception as e:
            log(f"rewind_choose({pane}): clearing input box failed: {e}")
        if "conversation" in label.lower() and not label.lower().startswith("summarize"):
            if p["uuid"]:
                _add_mark(session_id, p["uuid"])
        del _rewind_pending[session_id]
        _rewind_version[session_id] += 1
        return True, None


def live_scan_loop():
    tick = 0
    while True:
        try:
            sessions = scan_live_sessions()
            with _live_lock:
                _live_sessions.clear()
                _live_sessions.update(sessions)
            with open(LIVE_FILE, "w") as f:
                json.dump(sessions, f)
            drain_queue(sessions)
            rewind_expire_stale()
            # Uploaded attachments accumulate indefinitely otherwise --
            # ~hourly is plenty (720 * 5s), no need for this on every tick.
            if tick % 720 == 0:
                prune_old_uploads()
                prune_old_media()
        except Exception as e:
            log(f"live_scan_loop error: {e}")
        tick += 1
        time.sleep(5)


def get_live_sessions():
    with _live_lock:
        return dict(_live_sessions)


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------

def summarize_tool_use(name, tool_input):
    """Tool-aware summary, not a raw json.dumps of the input dict.

    json.dumps of a Bash call's {"command": "...multi-line..."} escapes
    every real newline in the command to the literal two characters
    backslash-n -- confirmed live (2026-09-05) that this is exactly what
    was rendering on-device as "...restart claude-agents.service\nsleep
    2\n..." instead of an actual multi-line command. Pulling the real
    field out and wrapping it as a fenced ```bash block instead means it
    flows through the app's own Markdown.kt/SyntaxHighlight.kt pipeline
    (already built) with real line breaks and syntax coloring, the way
    Claude Code's own CLI output reads.
    """
    if not isinstance(tool_input, dict):
        tool_input = {}
    if name == "Bash":
        cmd = tool_input.get("command", "")
        return f"→ Bash\n```bash\n{cmd}\n```"
    if name in ("Read", "Write", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        return f"→ {name}(`{path}`)"
    if name == "Edit":
        return f"→ Edit(`{tool_input.get('file_path', '')}`)"
    if name == "Glob":
        return f"→ Glob(`{tool_input.get('pattern', '')}`)"
    if name == "Grep":
        pattern = tool_input.get("pattern", "")
        path = tool_input.get("path", "")
        return f"→ Grep(`{pattern}`" + (f" in `{path}`)" if path else ")")
    if name in ("WebFetch", "WebSearch"):
        target = tool_input.get("url") or tool_input.get("query") or ""
        return f"→ {name}(`{target}`)"
    if name == "TodoWrite":
        return "→ TodoWrite(updated task list)"
    if name == "AskUserQuestion":
        lines = ["→ AskUserQuestion"]
        for q in tool_input.get("questions") or []:
            if not isinstance(q, dict):
                continue
            lines.append(f"**{q.get('question', '')}**")
            for o in q.get("options") or []:
                if isinstance(o, dict):
                    d = o.get("description")
                    lines.append(f"- {o.get('label', '')}" + (f" - {d}" if d else ""))
        return "\n".join(lines)
    try:
        arg_str = json.dumps(tool_input, ensure_ascii=False)[:300]
    except Exception:
        arg_str = ""
    return f"→ {name}({arg_str})"


def summarize_content_blocks(content):
    if isinstance(content, str):
        return embed_local_images(content)
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        t = block.get("type")
        if t == "text":
            parts.append(embed_local_images(block.get("text", "")) if block.get("text") else "")
        elif t == "image":
            parts.append(image_block_markdown(block))
        elif t == "tool_use":
            parts.append(summarize_tool_use(block.get("name", "?"), block.get("input", {})))
        elif t == "tool_result":
            c = block.get("content")
            if isinstance(c, str):
                parts.append(c[:2000])
            elif isinstance(c, list):
                for cc in c:
                    if not isinstance(cc, dict):
                        continue
                    ct = cc.get("type")
                    if ct == "text":
                        parts.append(cc.get("text", "")[:2000])
                    elif ct == "image":
                        # A screenshot Read (very common in this workflow)
                        # returns ONLY an image block, no text -- confirmed
                        # live (2026-09-05) that these whole exchanges were
                        # silently vanishing from the app (empty summary ->
                        # parse_transcript_line drops the line entirely),
                        # which is exactly what read as "skipping messages".
                        parts.append(image_block_markdown(cc))
                    elif ct == "tool_reference":
                        parts.append(f"[{cc.get('tool_name', 'tool')} reference]")
        # "thinking" blocks intentionally omitted (bandwidth + noise)
    return "\n".join(p for p in parts if p)


# Wrapper tags the harness itself injects as a synthetic `type: "user"`
# transcript line -- confirmed live 2026-09-07: a background-task
# completion notification showed up as a "YOU" bubble in the app (the
# transcript's message.role is literally "user" for these, same as a real
# human turn -- there is no other field that distinguishes them). None of
# these are something the human actually typed, so they get the same
# "not really you" reclassification as a tool_result below.
SYNTHETIC_USER_TAGS = (
    "task-notification", "local-command-stdout", "local-command-caveat",
    "command-name", "command-message", "system-reminder",
    "user-prompt-submit-hook",
)


# Claude Code records a long/multi-line paste (which is how tmux send-keys delivers a client's message) wrapped in
# <pasted_content id="..."> tags. Left in, the chat shows the raw tags and the client's exact-text match never retires
# its optimistic outbox bubble, so the message appears twice.
_PASTE_RE = re.compile(r'<pasted_content id="([0-9a-f]+)">\n?(.*?)\n?</pasted_content id="\1">', re.S)


def unwrap_pasted(text):
    out, n = _PASTE_RE.subn(lambda m: m.group(2), text)
    return out.strip() if n else text


def parse_transcript_line(line, line_no):
    try:
        d = json.loads(line)
    except Exception:
        return None
    t = d.get("type")
    if t == "attachment":
        # A message typed while Claude was mid-turn: Claude Code absorbs it into the running turn and records it as a
        # queued_command attachment (no plain `user` line is ever written for it), so without this the follow-up
        # never showed up in the chat at all.
        a = d.get("attachment") or {}
        if a.get("type") == "queued_command" and (a.get("origin") or {}).get("kind", "human") == "human":
            p = a.get("prompt")
            if isinstance(p, list):
                p = summarize_content_blocks(p)
            if isinstance(p, str):
                p = _CLIENT_NOTE_RE.sub("", unwrap_pasted(p), count=1)
            if isinstance(p, str) and p.strip() and not p.lstrip().startswith("<"):
                return {"line": line_no, "role": "user", "text": p, "ts": a.get("timestamp") or d.get("timestamp"),
                        "uuid": d.get("uuid")}
        return None
    if t not in ("user", "assistant"):
        return None
    msg = d.get("message") or {}
    role = msg.get("role", t)
    content = msg.get("content")
    error_type = None
    if d.get("isApiErrorMessage") is True:
        # Claude Code's own synthetic error turn (message.model is the
        # literal string "<synthetic>") -- not a real assistant reply, but
        # wire-formatted as one (type/role both "assistant"), so up to now
        # it just rendered as an ordinary bubble reading "Prompt is too
        # long" with nothing telling the human what that meant or that
        # anything could be done about it. Tagged here so the app can
        # render it distinctly and, for the context-limit case, offer a
        # one-tap /compact instead.
        err = d.get("error")
        preview = summarize_content_blocks(content)
        if err == "invalid_request" and "too long" in preview.lower():
            error_type = "context_limit"
        elif err == "rate_limit":
            error_type = "rate_limit"
        else:
            error_type = "api_error"
        role = "error"
    if role == "user" and d.get("isMeta") is True:
        # Harness-injected meta turn (e.g. the "[Image: original WxH ...]"
        # note that follows a screenshot Read) -- role is "user" on the wire
        # but the human never typed it; it rendered as a YOU bubble.
        role = "tool_result"
    elif role == "user":
        if isinstance(content, list):
            # A tool result is *also* wire-formatted as a `type: "user"`
            # line with message.role "user" -- it's the output of a
            # Bash/Read/etc call being fed back to Claude, not something
            # the human said. Confirmed live 2026-09-05: these were
            # rendering as "YOU" bubbles (a daemon status printout the
            # model itself produced looked like the user had typed it).
            block_types = {b.get("type") for b in content if isinstance(b, dict)}
            if block_types and block_types <= {"tool_result", "image", "tool_reference"}:
                role = "tool_result"
        elif isinstance(content, str):
            stripped = content.strip()
            if stripped.startswith("<") and stripped[1:].split(">", 1)[0].split(" ", 1)[0] in SYNTHETIC_USER_TAGS:
                role = "tool_result"
    text = summarize_content_blocks(content)
    if role == "user":
        text = _CLIENT_NOTE_RE.sub("", unwrap_pasted(text), count=1)
    if not text.strip():
        return None
    result = {
        "line": line_no,
        "role": role,
        "text": text,
        "ts": d.get("timestamp"),
        "uuid": d.get("uuid"),
    }
    if error_type:
        result["error_type"] = error_type
    return result


def first_user_text(path, max_lines=50):
    try:
        with open(path, "r", errors="ignore") as f:
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                m = parse_transcript_line(line, i)
                if m and m["role"] == "user":
                    return m["text"][:140]
    except Exception:
        pass
    return "(untitled)"


def parse_iso_ts(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


_stats_lock = threading.Lock()
_stats_state = {}


def scan_transcript_stats(path):
    """(line_count, last_message_epoch, context_tokens, real_messages).
    real_messages is the count of actual user/assistant lines -- used by
    list_conversations() to drop pure-metadata stub sessions (mode/
    permission-mode/bridge-session/cost-state etc, zero real content) from
    the list entirely. These are a known, harmless byproduct of
    restore_plan.py's tmux-restore --resume path: when it can't confidently
    resolve which prior conversation belongs in a given pane, it
    deliberately launches a *plain* claude session there rather than
    guessing wrong and resuming into someone else's history -- confirmed
    live 2026-09-07 by reading several of these end to end (nothing but
    mode/permission-mode/bridge-session/system/last-prompt/cost-state
    lines, no user or assistant message ever sent). The original
    conversation a pane was supposed to restore is untouched on disk
    either way; this only ever discards an empty stub, never real history.

    line_count is every physical line (matches the "since" cursor
    semantics used elsewhere -- a
    positional index into the raw file, not just message-producing lines).
    last_message_epoch is the *last real user/assistant message's own
    timestamp* field, not the file's mtime -- confirmed live (2026-09-05)
    that raw mtime is unreliable for "age": an idle, already-finished
    session can still get its file touched (attach/resume, a bare
    mode-line write) minutes after the last real exchange, which made
    long-idle conversations look freshly active and threw off both the
    AGE column and the whole list's sort order. Falls back to None if no
    timestamped user/assistant line exists at all (caller falls back to
    st_mtime in that case).

    context_tokens is input + cache_creation + cache_read from the *last*
    assistant message's own usage object -- same figure and same field
    formula as claude-usage-daemon.py's context_tokens_for (the ctrl+alt+c
    quickshell panel's TKNS column), captured here in the same forward pass
    rather than a second tail-window read of the file, since this loop
    already walks every line anyway."""
    # Incremental: transcripts reach 100+ MB and this runs on every change of
    # an active session (every /stream poll), so a per-path cursor remembers
    # the totals up to the last complete line and only appended bytes are
    # parsed. A truncated/replaced file restarts from zero.
    key = str(path)
    with _stats_lock:
        st = _stats_state.get(key)
        size = os.path.getsize(path)
        if st is None or size < st["off"]:
            st = {"off": 0, "n": 0, "real": 0, "last_ts": None, "ctx": None, "title": None}
            _stats_state[key] = st
        tail_partial = 0
        if size > st["off"]:
            with open(path, "rb") as f:
                f.seek(st["off"])
                data = f.read(size - st["off"])
            end = data.rfind(b"\n") + 1
            for line in data[:end].split(b"\n")[:-1]:
                st["n"] += 1
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                t = d.get("type")
                if t in ("user", "assistant"):
                    st["real"] += 1
                    ts = d.get("timestamp")
                    if ts:
                        st["last_ts"] = ts
                if t == "assistant":
                    usage = (d.get("message") or {}).get("usage")
                    if usage:
                        st["ctx"] = (
                            (usage.get("input_tokens") or 0)
                            + (usage.get("cache_creation_input_tokens") or 0)
                            + (usage.get("cache_read_input_tokens") or 0)
                        )
                # Claude Code's own title (see claude-history's parse_session);
                # a later ai-title line overwrites an earlier one.
                if t == "ai-title":
                    st["title"] = d.get("aiTitle") or st["title"]
            st["off"] += end
            if data[end:].strip():
                tail_partial = 1  # unfinished last line still counts as a line
        return (st["n"] + tail_partial, (parse_iso_ts(st["last_ts"]) if st["last_ts"] else None),
                st["ctx"], st["real"], st["title"])


HISTORY_CACHE_PATH = HOME / ".cache" / "claude-history-parse-cache.json"
_history_titles_cache = {"mtime": 0.0, "titles": {}}


def load_history_titles():
    """session_id -> ai_title, straight from the same cache the `claude-history`
    picker builds (~/.cache/claude-history-parse-cache.json). This is the
    real, human-set conversation title (what shows in tmux pane titles /
    the ctrl+alt+c quickshell panel) -- a first-user-message snippet is
    just a fallback for anything that tool hasn't indexed yet."""
    try:
        st = HISTORY_CACHE_PATH.stat()
    except OSError:
        return {}
    if st.st_mtime != _history_titles_cache["mtime"]:
        titles = {}
        try:
            data = json.loads(HISTORY_CACHE_PATH.read_text())
            for entry in (data.get("files") or {}).values():
                idx = entry.get("indexed") or {}
                sid = idx.get("session_id")
                title = idx.get("ai_title")
                if sid and title:
                    titles[sid] = title
        except Exception as e:
            log(f"history-titles: failed to load {HISTORY_CACHE_PATH}: {e}")
        _history_titles_cache["mtime"] = st.st_mtime
        _history_titles_cache["titles"] = titles
    return _history_titles_cache["titles"]


_conv_meta_cache = {}  # path -> (mtime, size, meta)


def conversation_meta(path, history_titles=None):
    st = path.stat()
    key = str(path)
    cached = _conv_meta_cache.get(key)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    owner_uuid = owner_account_uuid_of_jsonl(path)
    account_info = ACCOUNT_MAP.get(owner_uuid) if owner_uuid else None
    if not account_info:
        fk = account_dir_key_of_session(path.stem)
        account_info = next((v for v in ACCOUNT_MAP.values() if v["dir_key"] == fk), None) if fk else None
    if history_titles is None:
        history_titles = load_history_titles()
    line_count, last_message_epoch, context_tokens, real_messages, ai_title = scan_transcript_stats(path)
    # Preference order: this transcript's own ai-title line (freshest --
    # see scan_transcript_stats's doc), then the desktop claude-history
    # tool's separately cached copy of the same field (covers a session
    # this daemon hasn't rescanned since its mtime-keyed cache above was
    # last populated, but claude-history has), then a plain first-message
    # snippet for anything with no real title yet either way.
    title = ai_title or history_titles.get(path.stem) or first_user_text(path)
    meta = {
        "id": path.stem,
        "title": title,
        "mtime": last_message_epoch if last_message_epoch is not None else st.st_mtime,
        "line_count": line_count,
        "tokens": context_tokens,
        "context_pct": round(context_tokens / CONTEXT_WINDOW_TOKENS * 100) if context_tokens is not None else None,
        "real_messages": real_messages,
        "account": account_info["dir_key"] if account_info else "unknown",
        "account_label": account_info["label"] if account_info else "unknown",
    }
    _conv_meta_cache[key] = (st.st_mtime, st.st_size, meta)
    return meta


def _empty_live_meta(session_id, live_info):
    """Row for a live session that has no transcript yet (just spawned, no
    first message): Claude Code writes no jsonl until the first message, so
    without this the list omits it and the phone's sync deletes the row."""
    dir_key = live_info.get("dir_key")
    info = next((v for v in ACCOUNT_MAP.values() if v["dir_key"] == dir_key), None)
    return {
        "id": session_id, "title": "New conversation", "mtime": time.time(),
        "line_count": 0, "tokens": None, "context_pct": None,
        "account": dir_key or "unknown",
        "account_label": info["label"] if info else (dir_key or "unknown"),
        "live": {"pane": live_info["pane"], "confidence": live_info["confidence"], "status": live_info.get("status")},
    }


def list_conversations(account_filter=None):
    live = get_live_sessions()
    history_titles = load_history_titles()
    out = []
    seen_ids = set()
    for proj_dir in [d for root in PROJECTS_DIRS for d in root.iterdir() if d.is_dir()]:
        for f in proj_dir.glob("*.jsonl"):
            try:
                meta = dict(conversation_meta(f, history_titles))
            except Exception as e:
                log(f"meta failed for {f}: {e}")
                continue
            # Pure-metadata stub sessions (see scan_transcript_stats) --
            # restore_plan.py's tmux-restore fallback when it can't
            # confidently resolve which prior conversation belongs in a
            # pane. Not real conversations, just noise; skip them outright
            # rather than showing an empty "(untitled)" row that goes
            # nowhere useful if tapped.
            if meta.pop("real_messages", 0) == 0 and meta["id"] not in live:
                continue
            seen_ids.add(meta["id"])
            live_info = live.get(meta["id"])
            if live_info:
                meta["live"] = {"pane": live_info["pane"], "confidence": live_info["confidence"], "status": live_info.get("status")}
                if meta["account"] == "unknown":
                    meta["account"] = live_info["dir_key"]
            else:
                meta["live"] = None
                meta["exited_at"] = exited_at(meta["id"])
            if account_filter and meta["account"] != account_filter:
                continue
            out.append(meta)
    for sid, li in live.items():
        if sid not in seen_ids and li.get("confidence") == "exact" and re.fullmatch(r"[0-9a-fA-F-]{36}", sid) \
                and not PROJECTS_DIR_glob_by_id(sid):
            m = _empty_live_meta(sid, li)
            if not account_filter or m["account"] == account_filter:
                out.append(m)
    cm = _claude_index_meta()
    for m in out:            # message count and working directory, from the desktop's claude-fts-index (what the Ctrl+Alt+C panel shows)
        x = cm.get(m["id"])
        if x:
            m["msgs"], m["cwd"] = x.get("msgs"), x.get("cwd")
    tg = tags_load()
    for m in out:
        tx = tags_norm(tg.get(m["id"]))
        m["tags_text"], m["tags"] = tx, tags_flat(tx)
    out.sort(key=lambda m: m["mtime"], reverse=True)
    return out


TAGS_FILE = CONFIG_DIR / "tags.json"   # session_id -> [tag, ...], user-defined labels shown under the title
_tags_lock = threading.Lock()


def tags_load():
    try:
        d = json.loads(TAGS_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def tags_norm(v):
    """Tag text, one line per line the user typed, tags comma separated within a line. A legacy list is one line."""
    if isinstance(v, list):
        v = ", ".join(str(x) for x in v)
    lines, seen = [], set()
    for ln in str(v or "").split("\n")[:10]:
        row = []
        for t in ln.split(","):
            t = re.sub(r"\s+", " ", t).strip()[:40]
            if t and t.lower() not in seen and len(seen) < 20:
                seen.add(t.lower())
                row.append(t)
        if row:
            lines.append(", ".join(row))
    return "\n".join(lines)


def tags_flat(text):
    return [t.strip() for t in re.split(r"[,\n]", text or "") if t.strip()]


def tags_set(session_id, v):
    text = tags_norm(v)
    with _tags_lock:
        d = tags_load()
        if text:
            d[session_id] = text
        else:
            d.pop(session_id, None)
        tmp = TAGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(TAGS_FILE)
    return text


def find_conversation_path(session_id):
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", session_id or ""):
        return None
    return PROJECTS_DIR_glob_by_id(session_id)


_lineidx_lock = threading.Lock()
_lineidx = {}  # path -> {"off": byte end of last complete line, "starts": array of line start offsets}


def _line_starts(path):
    """Incrementally maintained byte offset of the start of every complete line,
    so a `since` cursor can seek instead of re-reading the file from line 0."""
    key = str(path)
    with _lineidx_lock:
        size = os.path.getsize(path)
        ix = _lineidx.get(key)
        if ix is None or size < ix["off"]:
            ix = {"off": 0, "starts": array("Q")}
            _lineidx[key] = ix
        if size > ix["off"]:
            base = ix["off"]
            buf = b""
            starts = ix["starts"]
            with open(path, "rb") as f:
                f.seek(base)
                remaining = size - base
                while remaining > 0:
                    chunk = f.read(min(8 << 20, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    buf += chunk
                    i = 0
                    while True:
                        j = buf.find(b"\n", i)
                        if j < 0:
                            break
                        starts.append(base + i)
                        i = j + 1
                    base += i
                    buf = buf[i:]
            ix["off"] = base
        return ix["starts"], ix["off"]


def read_messages_since(path, since_line, session_id=None):
    out = []
    dead = transcript_dead_lines(path, session_id or Path(path).stem)
    starts, end = _line_starts(path)
    since_line = max(0, since_line)
    if since_line >= len(starts):
        return out
    with open(path, "rb") as f:
        f.seek(starts[since_line])
        data = f.read(end - starts[since_line])
    for i, raw in enumerate(data.split(b"\n")[:-1], start=since_line):
        if i in dead:
            continue
        m = parse_transcript_line(raw.decode("utf-8", "ignore"), i)
        if m:
            out.append(m)
    return out


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

_rate_lock = threading.Lock()
_rate_hits = defaultdict(list)


# ---------------------------------------------------------------------------
# Send idempotency
#
# A spotty-connection retry means the phone can legitimately POST the exact
# same outbox row twice: the daemon delivers it (tmux send-keys, or a queue
# append) and returns 200, but the response never makes it back across the
# tunnel before OutboxLogic's request times out, so the row stays "pending"
# locally and the next drain re-POSTs the identical text. Without something
# to recognize that as the same send, that's a real duplicate -- either
# typed twice into a live Claude Code session, or double-queued so it fires
# twice once the session comes back live. HTTP/TCP and WireGuard's own
# Poly1305 auth tag already rule out a response silently arriving corrupted
# or truncated (a completed response is intact, full stop), so the actual
# gap is exactly-once *delivery*, not data integrity -- solved with a
# client-generated id per outbox row, not a content hash (the retried text
# is always byte-identical to the first attempt anyway, since it's the same
# DB row being resent).
# ---------------------------------------------------------------------------
_delivered_lock = threading.Lock()
_delivered = {}  # msg_id -> {"session_id", "result": {...}, "ts"}
DELIVERED_RETENTION_SEC = 7 * 86400


def _load_delivered():
    global _delivered
    try:
        data = json.loads(DELIVERED_FILE.read_text())
    except Exception:
        data = {}
    now = time.time()
    _delivered = {k: v for k, v in data.items() if now - v.get("ts", 0) < DELIVERED_RETENTION_SEC}


def _save_delivered():
    tmp = DELIVERED_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_delivered))
    tmp.replace(DELIVERED_FILE)


def record_send_result(msg_id, session_id, result):
    """Remembers the outcome of a client-generated send id so a retried
    POST with the same id replays the original result instead of acting
    (typing into tmux, or appending to the queue file) a second time."""
    if not msg_id:
        return
    with _delivered_lock:
        _delivered[msg_id] = {"session_id": session_id, "result": result, "ts": time.time()}
        if len(_delivered) % 20 == 0:  # cheap, infrequent prune-and-persist
            now = time.time()
            for k in [k for k, v in _delivered.items() if now - v.get("ts", 0) >= DELIVERED_RETENTION_SEC]:
                del _delivered[k]
        _save_delivered()


def lookup_send_result(msg_id):
    if not msg_id:
        return None
    with _delivered_lock:
        entry = _delivered.get(msg_id)
        return dict(entry["result"]) if entry else None


def rate_limited(ip, bucket, limit, window=10):
    now = time.time()
    key = (ip, bucket)
    with _rate_lock:
        hits = _rate_hits[key]
        hits[:] = [t for t in hits if now - t < window]
        if len(hits) >= limit:
            return True
        hits.append(now)
        return False


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "claude-agents/1.0"

    def log_message(self, fmt, *args):
        pass  # we do our own logging below

    def handle_error(self, request, client_address):
        # An Android client abandoning a long-poll /stream request mid-flight
        # (screen off, app backgrounded, tunnel blip) is routine and happens
        # constantly with dozens of concurrent phone polls -- the base
        # handler's default handle_error prints a full traceback to stderr
        # for it, which just floods `journalctl --user -u claude-agents`
        # with noise for something that isn't a real error. Anything else
        # still gets the real traceback.
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            log(f"client {client_address[0]} dropped mid-response: {exc}")
            return
        super().handle_error(request, client_address)

    def _reject(self, code, msg="denied"):
        body = json.dumps({"error": msg}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _client(self):
        c = (self.headers.get("X-Client-Caps") or "").strip().lower()
        return c if c in _CLIENT_NOTES else None

    def _send_image(self, f, mime):
        try:
            body = f.read_bytes()
        except OSError:
            return self._reject(404, "not found")
        mime = sniff_image_mime(body) or mime
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _security_check(self, bucket="read", limit=1000):
        ip = self.client_address[0]
        try:
            addr = ipaddress.ip_address(ip)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
        except Exception:
            log(f"deny: unparseable source {ip}")
            self._reject(403, "forbidden")
            return False
        if addr not in ALLOWED_SUBNET and not addr.is_loopback:
            log(f"deny: source {ip} not in {ALLOWED_SUBNET}")
            self._reject(403, "forbidden")
            return False
        # No token/cookie: the WireGuard subnet check above is the only auth, by
        # the owner's decision (2026-11-07). The Origin check below is not auth,
        # it stops a web page open in a WG-connected browser from driving this
        # API cross-site (browsers always send Origin on cross-origin POSTs).
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers.get('Host', '')}":
            log(f"deny: foreign Origin {origin!r} from {ip}")
            self._reject(403, "forbidden")
            return False
        if rate_limited(ip, bucket, limit):
            log(f"deny: rate limited {ip} ({bucket})")
            self._reject(429, "rate limited")
            return False
        return True

    def _serve_static(self, path):
        ent = WEB_STATIC.get(path)
        if not ent:
            return False
        try:
            body = (WEB_DIR / ent[0]).read_bytes()
        except OSError:
            return False
        self.send_response(200)
        self.send_header("Content-Type", ent[1])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)
        return True

    def _serve_dsl(self):
        """GET /dsl.js: the shared DSL engine (`.pragma library` QML JS) wrapped so it exposes one global, window.DSL,
        and adds nothing else to the page. Read from the desktop's file on every request, so the web search never lags
        behind the panels' grammar."""
        try:
            src = DSL_JS.read_text()
        except OSError:
            return False
        lines = src.split("\n")
        if lines and lines[0].startswith(".pragma"):
            lines[0] = "//"
        body = ("window.DSL=(function(){\n" + "\n".join(lines) +
                "\nreturn {makeSchema:makeSchema,parseQuery:parseQuery,selectRows:selectRows,termMatches:termMatches,"
                "resolveNames:resolveNames,resolveSortKeys:resolveSortKeys,substr:substr,tokenize:tokenize};})();\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)
        return True

    def _fts_hits(self, q):
        """session_id -> score for a full-text query over the Claude conversations (Recoll, via claude-history --fts)."""
        now = time.time()
        hit = _fts_cache.get(q)
        if hit and now - hit[0] < 60:
            return hit[1]
        r = subprocess.run([str(CLAUDE_HISTORY), "--fts", q], capture_output=True, text=True, timeout=30)
        out = {}
        for line in r.stdout.splitlines():
            sid, _, score = line.partition("\t")
            if sid:
                try:
                    out[sid] = float(score)
                except ValueError:
                    out[sid] = 0.0
        if len(_fts_cache) > 200:
            _fts_cache.clear()
        _fts_cache[q] = (now, out)
        return out

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path in WEB_STATIC and self._serve_static(urllib.parse.urlsplit(self.path).path):
            return
        if urllib.parse.urlsplit(self.path).path == "/dsl.js" and self._serve_dsl():
            return
        if not self._security_check():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        ip = self.client_address[0]

        if path == "/api/v1/accounts":
            by_key = {v["dir_key"]: v for v in ACCOUNT_MAP.values()}
            # every configured account, in ACCOUNT_DIRS order (claude7, ksr, claude9), even one whose .claude.json has no oauthAccount yet
            out = [{"dir_key": k, "label": by_key.get(k, {}).get("label") or ("claude1" if k == "claude" else "ksr" if k == "claude-ksr" else k),
                    "email": by_key.get(k, {}).get("email")} for k in ACCOUNT_DIRS]
            return self._ok(out)

        if path == "/api/v1/usage":
            try:
                d = json.loads(USAGE_STATE_FILE.read_text())
            except Exception:
                return self._ok({"accounts": [], "codex": None, "updated_at": None})
            return self._ok({"accounts": d.get("accounts", []), "codex": d.get("codex"), "updated_at": d.get("updated_at"),
                             "sessions": {k: [{x: v.get(x) for x in ("title", "status", "session_id", "context_tokens", "cwd")} for v in vs] for k, vs in (d.get("sessions") or {}).items()}})

        if path == "/api/v1/base-query":
            return self._ok(base_query_get())

        if path == "/api/v1/fts":
            q = ((qs.get("q") or [""])[0]).strip()[:200]
            if not q:
                return self._ok({"q": "", "hits": {}})
            try:
                return self._ok({"q": q, "hits": self._fts_hits(q)})
            except Exception as e:
                log(f"fts failed for {q!r}: {e}")
                return self._ok({"q": q, "hits": {}, "error": "full-text search unavailable"})

        if path == "/api/v1/conversations":
            account = (qs.get("account") or [None])[0]
            return self._ok(list_conversations(account))

        m = re.match(r"^/api/v1/media/([0-9a-f]{32})$", path)
        if m:
            for ext, mime in _MEDIA_MIME.items():
                f = MEDIA_DIR / f"{m.group(1)}.{ext}"
                if f.is_file():
                    return self._send_image(f, mime)
            return self._reject(404, "not found")

        m = re.match(r"^/api/v1/upload-img/([0-9a-f]{32})$", path)
        if m:
            f = UPLOADS_DIR / m.group(1)
            if not f.is_file():
                return self._reject(404, "not found")
            return self._send_image(f, "image/png")

        if path == "/api/v1/img":
            f = local_image_allowed((qs.get("p") or [""])[0])
            if not f:
                return self._reject(404, "not found")
            return self._send_image(f, _MEDIA_MIME.get(f.suffix.lower().lstrip(".").replace("jpeg", "jpg"), "image/png"))

        m = re.match(r"^/api/v1/attachments/([0-9a-f]{32})$", path)
        if m:
            attachment_id = m.group(1)
            # attachment_id is regex-validated hex above, before it ever
            # touches a filesystem path -- no path-traversal input reaches
            # here regardless of what a caller sends.
            meta_path = UPLOADS_DIR / f"{attachment_id}.json"
            blob_path = UPLOADS_DIR / attachment_id
            if not (meta_path.is_file() and blob_path.is_file()):
                return self._reject(404, "not found")
            try:
                meta = json.loads(meta_path.read_text())
                data = blob_path.read_bytes()
            except Exception as e:
                log(f"attachment read failed for {attachment_id}: {e}")
                return self._reject(500, "read failed")
            return self._ok({
                "filename": meta.get("filename", "file"),
                "mime_type": meta.get("mime_type", "application/octet-stream"),
                "size": len(data),
                "data_base64": base64.b64encode(data).decode("ascii"),
            })

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/messages$", path)
        if m:
            session_id = m.group(1)
            p = find_conversation_path(session_id)
            if not p:
                return self._reject(404, "not found")
            since = int((qs.get("since") or ["0"])[0])
            meta = conversation_meta(p)
            return self._ok({
                "messages": read_messages_since(p, since, session_id),
                "dead_lines": sorted(transcript_dead_lines(p, session_id)),
                "context_pct": meta.get("context_pct"),
            })

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/stream$", path)
        if m:
            session_id = m.group(1)
            p = find_conversation_path(session_id)
            if not p:
                return self._reject(404, "not found")
            since = int((qs.get("since") or ["0"])[0])
            timeout = min(float((qs.get("timeout") or ["25"])[0]), 30.0)
            deadline = time.time() + timeout
            # Full re-parse from line 0 is the expensive part (a 20k-line
            # transcript costs real CPU+churn) -- only worth paying once the
            # file has actually grown, not on every 1s tick of a 25s wait.
            # Confirmed the naive re-read-every-second version was the
            # actual cause of daemon RSS climbing toward MemoryMax during
            # normal ChatActivity polling, not a real leak elsewhere.
            last_size = -1
            msgs = []
            # A busy -> idle flip (or vice versa) with *no* new transcript
            # content in between used to have no early-exit at all here --
            # only new message bytes broke the wait, so the "Claude is
            # working…" indicator could sit stale for up to the full
            # timeout (confirmed live 2026-09-08: a 2s turn, but the
            # indicator kept spinning 20-30s after it actually finished).
            # get_live_sessions() is a cheap in-memory dict read (populated
            # by the daemon's own 5s background scan, not re-scanned per
            # request), so checking it on the same 1s tick this loop
            # already has is essentially free.
            initial_status = (get_live_sessions().get(session_id) or {}).get("status")
            initial_rewind_ver = _rewind_version[session_id]
            while time.time() < deadline:
                try:
                    cur_size = p.stat().st_size
                except OSError:
                    break
                if cur_size != last_size:
                    last_size = cur_size
                    msgs = read_messages_since(p, since, session_id)
                    if msgs:
                        break
                if _rewind_version[session_id] != initial_rewind_ver:
                    break
                cur_status = (get_live_sessions().get(session_id) or {}).get("status")
                if cur_status != initial_status:
                    break
                time.sleep(1)
            live = get_live_sessions().get(session_id)
            status = live.get("status") if live else None
            meta = conversation_meta(p)
            return self._ok({
                "messages": msgs,
                "status": status,
                "context_pct": meta.get("context_pct"),
                "dead_lines": sorted(transcript_dead_lines(p, session_id)),
                "question": find_pending_question(p) or rewind_pending_question(session_id),
            })

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/queue$", path)
        if m:
            session_id = m.group(1)
            qfile = QUEUE_DIR / f"{session_id}.jsonl"
            items = []
            if qfile.exists():
                for line in qfile.read_text().splitlines():
                    try:
                        items.append(json.loads(line))
                    except Exception:
                        pass
            return self._ok({"queued": items})

        log(f"404 {ip} GET {path}")
        self._reject(404, "not found")

    def do_POST(self):
        # sends land in a live tmux pane or a durable queue -- keep this
        # bucket tight regardless of how generous reads are, since it's the
        # one endpoint that can inject text into a session.
        if not self._security_check(bucket="send", limit=15):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        ip = self.client_address[0]

        if path == "/api/v1/base-query":
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 100_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            q = body.get("query", "")
            if not isinstance(q, str):
                return self._reject(400, "bad query")
            return self._ok(base_query_set(q.strip()[:20000]))

        if path == "/api/v1/spawn":
            # Tighter than the "send" bucket - this starts a real Claude
            # Code process per call, not just a keystroke into an existing
            # one.
            if rate_limited(ip, "spawn", limit=5, window=60):
                log(f"deny: spawn rate limited {ip}")
                return self._reject(429, "rate limited")
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            account = body.get("account", "claude2")
            text = body.get("text", "")
            if not isinstance(text, str):
                return self._reject(400, "bad text")
            text = text.strip()[:20000]

            session_id, err = spawn_session(account, with_client_note("new", text, self._client(), force=True) if text else text, background=bool(body.get("async")))
            if err:
                log(f"spawn: failed for {ip}: {err}")
                return self._reject(500, err)
            log(f"spawn: started {session_id} (account={account}) for {ip}")
            out = {"session_id": session_id, "account": account}
            # Same row shape as the list endpoint, so the phone can show
            # the new conversation immediately instead of waiting out a
            # full list sync.
            try:
                live = get_live_sessions().get(session_id)
                jp = PROJECTS_DIR_glob_by_id(session_id)
                meta = dict(conversation_meta(jp)) if jp else _empty_live_meta(
                    session_id, live or {"dir_key": account, "pane": "", "confidence": "exact"})
                meta.pop("real_messages", None)
                if live or jp:
                    meta["live"] = {"pane": live["pane"], "confidence": live["confidence"], "status": live.get("status")} if live else None
                # else: just spawned, live scan hasn't seen it yet -- keep the placeholder live marker
                if not jp and account in ACCOUNT_DIRS:
                    meta["account"] = account
                    meta["account_label"] = _empty_live_meta(session_id, {"dir_key": account, "pane": "", "confidence": "exact"})["account_label"]
                if meta.get("account") == "unknown":
                    meta["account"] = account
                out["conversation"] = meta
            except Exception as e:
                log(f"spawn: meta for {session_id} failed: {e}")
            return self._ok(out)

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/answer$", path)
        if m:
            session_id = m.group(1)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 100_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            p = find_conversation_path(session_id)
            live = get_live_sessions().get(session_id)
            if not p or not live:
                return self._reject(409, "session not live")
            rq = rewind_pending_question(session_id)
            if rq and rq["id"] == body.get("tool_use_id"):
                if body.get("dismiss") is True:
                    ok = rewind_cancel(session_id, rq["id"])
                    return self._ok({"ok": True}) if ok else self._reject(409, "no matching rewind")
                answers = body.get("answers")
                sel = (answers[0].get("selected") or []) if isinstance(answers, list) and answers and isinstance(answers[0], dict) else []
                ok, err = rewind_choose(session_id, rq["id"], sel[0] if len(sel) == 1 else None)
                log(f"rewind choose: {session_id} from {ip}: {'ok' if ok else err}")
                return self._ok({"ok": True}) if ok else self._reject(409, err or "failed")
            pending = find_pending_question(p)
            if not pending or pending["id"] != body.get("tool_use_id"):
                return self._reject(409, "no matching pending question")
            if body.get("dismiss") is True:
                ok, err = dismiss_question(live["pane"]), None
            else:
                answers = body.get("answers")
                if not isinstance(answers, list):
                    return self._reject(400, "bad answers")
                ok, err = answer_question(live["pane"], pending, answers)
            log(f"answer: {session_id} via {live['pane']} from {ip}: {'ok' if ok else err}")
            if not ok:
                return self._reject(409, err or "failed")
            return self._ok({"ok": True})

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/tags$", path)
        if m:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 10_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            tx = tags_set(m.group(1), body["text"] if "text" in body else body.get("tags"))
            return self._ok({"tags": tags_flat(tx), "tags_text": tx})

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/exit$", path)
        if m:
            if rate_limited(ip, "spawn", limit=5, window=60):
                return self._reject(429, "rate limited")
            ok, err = exit_session(m.group(1))
            log(f"exit: {m.group(1)} from {ip}: {'ok' if ok else err}")
            if not ok:
                return self._reject(409, err or "failed")
            return self._ok({"ok": True})

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/rewind$", path)
        if m:
            if rate_limited(ip, "spawn", limit=5, window=60):
                return self._reject(429, "rate limited")
            session_id = m.group(1)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 10_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            line_no = body.get("line")
            if not isinstance(line_no, int) or isinstance(line_no, bool):
                return self._reject(400, "bad line")
            q, err = rewind_start(session_id, line_no)
            log(f"rewind start: {session_id} line={line_no} from {ip}: {'ok' if q else err}")
            if err:
                return self._reject(409, err)
            return self._ok({"question": q})

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/restore$", path)
        if m:
            if rate_limited(ip, "spawn", limit=5, window=60):
                log(f"deny: restore rate limited {ip}")
                return self._reject(429, "rate limited")
            session_id = m.group(1)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 10_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            line_no = body.get("line")
            if not isinstance(line_no, int) or isinstance(line_no, bool):
                return self._reject(400, "bad line")
            with _restore_lock:  # NOT _resume_lock_for: resume_session takes that one itself
                kept, err = restore_conversation(session_id, line_no)
            log(f"restore: {session_id} line={line_no} from {ip}: {'ok kept=' + str(kept) if not err else err}")
            if err and kept is None:
                return self._reject(409, err)
            return self._ok({"ok": True, "kept_line": kept, "warning": err})

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/resume$", path)
        if m:
            # Archive view's send action: the conversation has no live
            # tmux pane, so relaunch it via `claude --resume` instead of
            # queuing text at nothing (see resume_session). Same "spawn a
            # real process" cost as /spawn, so it shares that tighter rate
            # bucket rather than plain /send's.
            if rate_limited(ip, "spawn", limit=5, window=60):
                log(f"deny: resume rate limited {ip}")
                return self._reject(429, "rate limited")
            session_id = m.group(1)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            text = body.get("text", "")
            if not isinstance(text, str):
                return self._reject(400, "bad text")
            text = text.strip()[:20000]
            msg_id = body.get("id")
            if not (isinstance(msg_id, str) and msg_id):
                msg_id = None
                log(f"resume: no id from {ip} (older client build) -- can't dedupe a retry of this one")

            if msg_id:
                replay = lookup_send_result(msg_id)
                if replay is not None:
                    log(f"resume: replay id={msg_id} for {session_id} from {ip} (already handled, not re-sent)")
                    replay = dict(replay)
                    replay["replayed"] = True
                    return self._ok(replay)

            live = get_live_sessions().get(session_id)
            if live:
                # Already running again by the time this request landed --
                # deliver like a normal /send instead of resuming a second
                # process against the same session id.
                result = deliver_text_to_conversation(session_id, text, msg_id, ip, log_prefix="resume", client=self._client())
                return self._ok(result)

            new_session_id, err = resume_session(session_id, text)
            if err:
                log(f"resume: failed for {session_id} from {ip}: {err}")
                return self._reject(500, err)
            result = {"delivered": True, "via": "tmux", "resumed": True}
            record_send_result(msg_id, session_id, result)
            log(f"resume: relaunched {session_id} for {ip}")
            return self._ok(result)

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/send$", path)
        if m:
            session_id = m.group(1)
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            text = body.get("text", "")
            if not isinstance(text, str):
                return self._reject(400, "bad text")
            text = text.strip()[:20000]
            msg_id = body.get("id")
            if not (isinstance(msg_id, str) and msg_id):
                msg_id = None
                log(f"send: no id from {ip} (older client build) -- can't dedupe a retry of this one")
            result = deliver_text_to_conversation(session_id, text, msg_id, ip, client=self._client())
            return self._ok(result)

        m = re.match(r"^/api/v1/conversations/([0-9a-fA-F-]{36})/attachments$", path)
        if m:
            session_id = m.group(1)
            # a freshly spawned chat has a live pane but no transcript file until its first message
            if not find_conversation_path(session_id) and not get_live_sessions().get(session_id) and session_id not in PENDING_SPAWNS:
                return self._reject(404, "not found")
            if rate_limited(ip, "upload", limit=UPLOAD_RATE_LIMIT, window=60):
                log(f"deny: upload rate limited {ip}")
                return self._reject(429, "rate limited")
            length = int(self.headers.get("Content-Length", "0"))
            # Rejected before ever reading the body -- an oversized upload
            # must never be buffered into memory first and validated after.
            # Base64 inflates size by ~4/3, so the raw request is checked
            # against that inflated ceiling; the decoded-bytes size is
            # re-checked below regardless (a malformed/truncated encoding
            # could still slip a bigger payload past this first gate).
            if length <= 0 or length > int(MAX_UPLOAD_BYTES * 4 / 3) * MAX_UPLOAD_FILES + 4096:
                return self._reject(400, "bad request")
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                return self._reject(400, "bad json")
            # one file (legacy: filename/mime_type/data_base64 at top level) or several in "files" -> ONE message
            items = body.get("files") if isinstance(body.get("files"), list) else [body]
            if not items or len(items) > MAX_UPLOAD_FILES:
                return self._reject(400, "bad files")
            caption = body.get("caption") or ""
            if not isinstance(caption, str):
                return self._reject(400, "bad caption")
            caption = caption[:2000]
            decoded = []
            for it in items:
                if not isinstance(it, dict):
                    return self._reject(400, "bad files")
                filename, mime_type, data_b64 = it.get("filename"), it.get("mime_type"), it.get("data_base64")
                if not isinstance(filename, str) or not filename.strip():
                    return self._reject(400, "missing filename")
                if not isinstance(mime_type, str) or not mime_type.strip():
                    return self._reject(400, "missing mime_type")
                if not isinstance(data_b64, str) or not data_b64:
                    return self._reject(400, "missing data_base64")
                try:
                    data = base64.b64decode(data_b64, validate=True)
                except Exception:
                    return self._reject(400, "bad base64")
                if len(data) == 0 or len(data) > MAX_UPLOAD_BYTES:
                    return self._reject(400, "file too large or empty")
                decoded.append((filename, mime_type, data))
            msg_id = body.get("id")
            if not (isinstance(msg_id, str) and msg_id):
                msg_id = None
            if msg_id:
                replay = lookup_send_result(msg_id)
                if replay is not None:
                    log(f"upload: replay id={msg_id} for {session_id} from {ip} (already handled, not re-sent)")
                    replay = dict(replay)
                    replay["replayed"] = True
                    return self._ok(replay)
            refs, ids = [], []
            for filename, mime_type, data in decoded:
                try:
                    attachment_id, stored_mime = save_attachment(session_id, filename, mime_type, data)
                except Exception as e:
                    log(f"upload: failed to store attachment for {session_id} from {ip}: {e}")
                    return self._reject(500, "failed to store attachment")
                kind = "image" if stored_mime.startswith("image/") else "file"
                refs.append(f"[{kind} attached: {UPLOADS_DIR / attachment_id}, original name: {filename}, {len(data)} bytes]")
                ids.append(attachment_id)
            ref_text = "\n".join(refs)
            if caption.strip():
                ref_text += f"\n{caption}"
            result = deliver_text_to_conversation(session_id, ref_text, msg_id, ip, log_prefix="upload")
            result["attachment_id"] = ids[0]
            result["attachment_ids"] = ids
            return self._ok(result)

        log(f"404 {ip} POST {path}")
        self._reject(404, "not found")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    _load_delivered()
    t = threading.Thread(target=live_scan_loop, daemon=True)
    t.start()
    srv = Server((BIND_IP, PORT), Handler)
    log(f"claude-agents listening on {BIND_IP}:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
