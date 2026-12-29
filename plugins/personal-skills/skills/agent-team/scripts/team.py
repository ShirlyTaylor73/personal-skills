#!/usr/bin/env python3
"""Shared roster, task board and mailbox for a team of coding agents.

Standard library only, so any agent that can run a shell command can join.
State: $AGENT_TEAMS_HOME/<team>/team.db (default ~/.agent-teams). Keep it on a
local disk: SQLite locking is not reliable on network file systems.

Exit codes: 0 ok, 1 error, 2 usage, 3 nothing available right now.
"""
import argparse
import json
import os
import posixpath
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

NOTHING = 3
MAX_TEXT = 8000
STATUSES = ("todo", "doing", "blocked", "done", "cancelled")
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE members(
  name TEXT PRIMARY KEY, role TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '',
  via TEXT NOT NULL DEFAULT 'poll', address TEXT NOT NULL DEFAULT '',
  cwd TEXT NOT NULL DEFAULT '', seen REAL);
CREATE TABLE tasks(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
  assignee TEXT, owner TEXT, status TEXT NOT NULL DEFAULT 'todo',
  files TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
CREATE TABLE deps(task INTEGER NOT NULL, needs INTEGER NOT NULL, PRIMARY KEY(task, needs));
CREATE TABLE messages(
  id INTEGER PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT NOT NULL,
  body TEXT NOT NULL, sent REAL NOT NULL, read REAL);
CREATE TABLE events(id INTEGER PRIMARY KEY, at REAL NOT NULL, who TEXT NOT NULL, what TEXT NOT NULL);
"""


class TeamError(Exception):
    pass


def home():
    return Path(os.environ.get("AGENT_TEAMS_HOME") or Path.home() / ".agent-teams").expanduser()


def check_name(value, what):
    if not re.fullmatch(r"\w[\w.-]{0,63}", value or ""):
        raise TeamError(f"invalid {what} name {value!r}: use letters, digits, '_', '-', '.'")
    return value


def db_path(team):
    return home() / check_name(team, "team") / "team.db"


def connect(team):
    path = db_path(team)
    if not path.exists():
        raise TeamError(f"no team {team!r} under {home()} (create it with: init)")
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def write(con):
    """Take the write lock before reading, so check-then-update is atomic."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def meta(con, key, default=""):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def event(con, who, what):
    con.execute("INSERT INTO events(at, who, what) VALUES(?,?,?)", (time.time(), who, what))


def member(con, name):
    row = con.execute("SELECT * FROM members WHERE name=?", (name,)).fetchone()
    if not row:
        names = ", ".join(r["name"] for r in con.execute("SELECT name FROM members ORDER BY name"))
        raise TeamError(f"no member {name!r}; members: {names}")
    return row


def get_task(con, task_id):
    row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise TeamError(f"no task #{task_id}")
    return row


def needs(con, task_id):
    return [r["needs"] for r in con.execute("SELECT needs FROM deps WHERE task=? ORDER BY needs", (task_id,))]


def open_needs(con, task_id):
    return [r["id"] for r in con.execute(
        "SELECT p.id FROM deps d JOIN tasks p ON p.id=d.needs WHERE d.task=? AND p.status!='done' ORDER BY p.id",
        (task_id,))]


def norm_path(value):
    value = re.sub(r"(/\*{1,2})+$", "", value.strip()) or "."
    if any(c in value for c in "*?["):
        raise TeamError(f"--files takes files or directories, not patterns: {value!r}")
    value = posixpath.normpath(value)
    if value.startswith("/") or value.split("/")[0] == "..":
        raise TeamError(f"--files must be relative to the repository root: {value!r}")
    return value


def overlap(a, b):
    return any(x == y or "." in (x, y) or x.startswith(y + "/") or y.startswith(x + "/") for x in a for y in b)


def file_conflicts(con, task):
    # A blocked task counts too: its files may hold half-finished edits.
    mine = json.loads(task["files"])
    return [r["id"] for r in con.execute("SELECT id, files FROM tasks WHERE status IN ('doing','blocked') AND id!=?", (task["id"],))
            if overlap(mine, json.loads(r["files"]))]


def why_not(con, task, name):
    """Reason `name` cannot start `task` now, or None."""
    if task["status"] != "todo":
        return f"is {task['status']}" + (f" (owner {task['owner']})" if task["owner"] else "")
    if task["assignee"] and task["assignee"] != name:
        return f"is reserved for {task['assignee']}"
    waiting = open_needs(con, task["id"])
    if waiting:
        return "waits for " + ", ".join(f"#{i}" for i in waiting)
    busy = file_conflicts(con, task)
    if busy:
        return "touches the same files as unfinished " + ", ".join(f"#{i}" for i in busy)
    return None


def next_task(con, name):
    # Tasks reserved for this member come before tasks open to anyone.
    for task in con.execute("SELECT * FROM tasks WHERE status='todo' ORDER BY assignee IS NULL, id").fetchall():
        if why_not(con, task, name) is None:
            return task
    return None


def show_task(con, task):
    lines = [f"#{task['id']} [{task['status']}] {task['title']}"]
    for label, value in (
        ("owner", task["owner"]), ("reserved for", task["assignee"]),
        ("needs", ", ".join(f"#{i}" for i in needs(con, task["id"]))),
        ("files", ", ".join(json.loads(task["files"]))), ("note", task["note"])):
        if value:
            lines.append(f"  {label}: {value}")
    if task["body"]:
        lines += ["", task["body"]]
    for dep in needs(con, task["id"]):
        row = get_task(con, dep)
        if row["note"]:
            lines += ["", f"Result of #{dep} ({row['title']}, by {row['owner'] or '?'}):", row["note"]]
    return "\n".join(lines)


def wake_hint(con, row, team):
    """What the caller must do so that this member notices, if anything."""
    if row["via"] == "t3" and not row["address"]:
        # Not started yet: only the lead can start it.
        lead = member(con, meta(con, "lead"))
        if lead["via"] == "t3" and lead["address"]:
            return (f"{row['name']} is not started yet. wake {lead['name']}: t3_thread_send threadId={lead['address']} "
                    f"message=\"Team {team}: {row['name']} has mail or work. Start this member.\"")
        return f"{row['name']} is not started yet; the lead starts it"
    if row["via"] == "t3":
        return (f"wake {row['name']}: t3_thread_send threadId={row['address']} "
                f"message=\"Team {team}: you have mail or work. Run inbox, then claim.\"")
    if row["via"] == "cli":
        return f"{row['name']} is a CLI session ({row['agent']} {row['address']}): the lead resumes it if it has stopped"
    return f"{row['name']} polls the board; no wake-up needed"


def text_arg(args):
    text = sys.stdin.read() if args.text == "-" else args.text
    text = (text or "").strip()
    if len(text) > MAX_TEXT:
        raise TeamError(f"text is {len(text)} characters, limit {MAX_TEXT}: write it to a file and send the path")
    return text


def cmd_init(args):
    path = db_path(args.team)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        raise TeamError(f"team {args.team!r} already exists: {path}")
    con = connect(args.team)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("BEGIN;" + SCHEMA + "COMMIT;")
    with write(con):
        con.executemany("INSERT INTO meta VALUES(?,?)", [
            ("goal", args.goal), ("state", "open"), ("lead", check_name(args.lead, "member")),
            ("max_messages", str(args.max_messages))])
        con.execute("INSERT INTO members(name, role, via, address, agent) VALUES(?,?,?,?,?)",
                    (args.lead, "lead", args.via, args.address, args.agent))
        event(con, args.lead, "created team")
    print(f"team {args.team} ready: {path}")


def cmd_member(args):
    con = connect(args.team)
    check_name(args.name, "member")
    if args.name == "all":
        raise TeamError("'all' is reserved for broadcasts")
    fields = {k: getattr(args, k) for k in ("role", "agent", "via", "address", "cwd") if getattr(args, k) is not None}
    with write(con):
        con.execute("INSERT OR IGNORE INTO members(name) VALUES(?)", (args.name,))
        for key, value in fields.items():
            con.execute(f"UPDATE members SET {key}=? WHERE name=?", (value, args.name))
        event(con, args.name, "member saved")
    print(f"member {args.name} saved")


def cmd_add(args):
    con = connect(args.team)
    body = text_arg(args)
    files = sorted({norm_path(f) for f in args.files})
    with write(con):
        if args.assignee:
            member(con, args.assignee)
        for dep in args.needs:
            get_task(con, dep)
        cur = con.execute("INSERT INTO tasks(title, body, assignee, files, updated) VALUES(?,?,?,?,?)",
                          (args.title, body, args.assignee, json.dumps(files), time.time()))
        # A new task can only need existing ones, so cycles are impossible.
        con.executemany("INSERT INTO deps VALUES(?,?)", [(cur.lastrowid, d) for d in sorted(set(args.needs))])
        event(con, "-", f"added #{cur.lastrowid} {args.title}")
    print(f"added #{cur.lastrowid} {args.title}")


def cmd_claim(args):
    con = connect(args.team)
    with write(con):
        member(con, args.me)
        if meta(con, "state") != "open":
            print("team is closed: stop working and finish your turn")
            return NOTHING
        held = con.execute("SELECT id FROM tasks WHERE owner=? AND status='doing'", (args.me,)).fetchone()
        if held:
            raise TeamError(f"you still hold #{held['id']}: finish it with done, block or release first")
        if args.id:
            task = get_task(con, args.id)
            reason = why_not(con, task, args.me)
            if reason:
                print(f"#{args.id} {reason}")
                return NOTHING
        else:
            task = next_task(con, args.me)
            if not task:
                left = con.execute("SELECT count(*) FROM tasks WHERE status IN ('todo','doing','blocked')").fetchone()[0]
                print(f"nothing to claim now; {left} task(s) unfinished in the team")
                return NOTHING
        now = time.time()
        con.execute("UPDATE tasks SET status='doing', owner=?, updated=? WHERE id=?", (args.me, now, task["id"]))
        con.execute("UPDATE members SET seen=? WHERE name=?", (now, args.me))
        event(con, args.me, f"claimed #{task['id']}")
    print(show_task(con, get_task(con, task["id"])))


def finish(args, status, verb):
    con = connect(args.team)
    text = text_arg(args)
    if not text:
        raise TeamError("say what happened: the text is what teammates and the lead rely on")
    with write(con):
        task = get_task(con, args.id)
        if task["owner"] != args.me or task["status"] != "doing":
            raise TeamError(f"#{args.id} is not yours any more ({task['status']}, owner {task['owner'] or 'nobody'}): "
                            "do not overwrite others' work; read your inbox")
        con.execute("UPDATE tasks SET status=?, note=?, updated=? WHERE id=?", (status, text, time.time(), args.id))
        event(con, args.me, f"{verb} #{args.id}")
    print(f"{verb} #{args.id}")
    if status == "blocked":
        print(wake_hint(con, member(con, meta(con, "lead")), args.team))
        return
    for row in con.execute("SELECT t.* FROM tasks t JOIN deps d ON d.task=t.id WHERE d.needs=? AND t.status='todo'",
                           (args.id,)).fetchall():
        if open_needs(con, row["id"]):
            continue
        print(f"#{row['id']} {row['title']} is now ready" + ("" if row["assignee"] else " for anyone"))
        if row["assignee"] and row["assignee"] != args.me:
            print("  " + wake_hint(con, member(con, row["assignee"]), args.team))


def cmd_done(args):
    return finish(args, "done", "finished")


def cmd_block(args):
    return finish(args, "blocked", "blocked")


def cmd_reopen(args):
    """Put a task back to todo: own task given up, or the lead takes it back or rejects it."""
    con = connect(args.team)
    text = text_arg(args)
    with write(con):
        task = get_task(con, args.id)
        if args.me not in (task["owner"], meta(con, "lead")):
            raise TeamError(f"only the owner ({task['owner'] or 'nobody'}) or the lead can put #{args.id} back")
        if args.assignee:
            member(con, args.assignee)
        con.execute("UPDATE tasks SET status='todo', owner=NULL, assignee=COALESCE(?, assignee), note=?, updated=? WHERE id=?",
                    (args.assignee, text or task["note"], time.time(), args.id))
        event(con, args.me, f"put back #{args.id}")
        started = [r["id"] for r in con.execute(
            "SELECT t.id FROM tasks t JOIN deps d ON d.task=t.id WHERE d.needs=? AND t.status IN ('doing','done')", (args.id,))]
    print(f"#{args.id} is todo again")
    if started:
        print("built on the old result, check them: " + ", ".join(f"#{i}" for i in started))


def cmd_cancel(args):
    con = connect(args.team)
    with write(con):
        if args.me != meta(con, "lead"):
            raise TeamError("only the lead cancels tasks")
        get_task(con, args.id)
        con.execute("UPDATE tasks SET status='cancelled', note=?, updated=? WHERE id=?", (text_arg(args), time.time(), args.id))
        stuck = [r["task"] for r in con.execute(
            "SELECT task FROM deps d JOIN tasks t ON t.id=d.task WHERE d.needs=? AND t.status='todo'", (args.id,))]
        event(con, args.me, f"cancelled #{args.id}")
    print(f"cancelled #{args.id}")
    if stuck:
        print("can no longer start, cancel or re-add them: " + ", ".join(f"#{i}" for i in stuck))


def cmd_send(args):
    con = connect(args.team)
    text = text_arg(args)
    if not text:
        raise TeamError("empty message")
    with write(con):
        member(con, args.me)
        if args.to == "all":
            rows = con.execute("SELECT * FROM members WHERE name!=? ORDER BY name", (args.me,)).fetchall()
        else:
            rows = [member(con, args.to)]
        limit = int(meta(con, "max_messages"))
        sent = con.execute("SELECT count(*) FROM messages WHERE sender=?", (args.me,)).fetchone()[0]
        if args.me != meta(con, "lead") and sent + len(rows) > limit:
            raise TeamError(f"message limit reached ({limit}): decide yourself, or block your task and let the lead decide")
        con.executemany("INSERT INTO messages(sender, recipient, body, sent) VALUES(?,?,?,?)",
                        [(args.me, r["name"], text, time.time()) for r in rows])
    for row in rows:
        print(f"stored for {row['name']}. {wake_hint(con, row, args.team)}")


def cmd_inbox(args):
    con = connect(args.team)
    with write(con):
        member(con, args.me)
        rows = con.execute("SELECT * FROM messages WHERE recipient=? AND (read IS NULL OR ?) ORDER BY id",
                           (args.me, args.all)).fetchall()
        if not args.peek:
            con.execute("UPDATE messages SET read=? WHERE recipient=? AND read IS NULL", (time.time(), args.me))
    if not rows:
        print("no new messages")
    for row in rows:
        print(f"--- {row['id']} from {row['sender']} at {clock(row['sent'])}\n{row['body']}")


def cmd_wait(args):
    con = connect(args.team)
    member(con, args.me)
    deadline = time.monotonic() + args.timeout
    while True:
        con.execute("UPDATE members SET seen=? WHERE name=?", (time.time(), args.me))
        found = []
        unread = con.execute("SELECT count(*) FROM messages WHERE recipient=? AND read IS NULL", (args.me,)).fetchone()[0]
        if unread:
            found.append(f"{unread} new message(s): run inbox")
        if meta(con, "state") != "open":
            found.append("team is closed: finish your turn")
        elif not args.mail_only:
            task = next_task(con, args.me)
            if task:
                found.append(f"#{task['id']} {task['title']} can be claimed: run claim")
        if found:
            print("\n".join(found))
            return 0
        if time.monotonic() >= deadline:
            print("nothing yet")
            return NOTHING
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def clock(value):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(value)) if value else "never"


def cmd_status(args):
    con = connect(args.team)
    members = con.execute("SELECT * FROM members ORDER BY role!='lead', name").fetchall()
    tasks = con.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    if args.json:
        print(json.dumps({
            "team": args.team, "goal": meta(con, "goal"), "state": meta(con, "state"), "lead": meta(con, "lead"),
            "members": [dict(m) for m in members],
            "tasks": [dict(t, files=json.loads(t["files"]), needs=needs(con, t["id"])) for t in tasks],
            "messages": [dict(m) for m in con.execute("SELECT * FROM messages ORDER BY id")],
            "events": [dict(e) for e in con.execute("SELECT * FROM events ORDER BY id")],
        }, ensure_ascii=False, indent=2))
        return
    counts = ", ".join(f"{s} {n}" for s in STATUSES for n in [sum(t["status"] == s for t in tasks)] if n)
    print(f"{args.team} ({meta(con, 'state')}): {meta(con, 'goal')}\n{counts or 'no tasks'}\n\nMembers")
    for m in members:
        unread = con.execute("SELECT count(*) FROM messages WHERE recipient=? AND read IS NULL", (m["name"],)).fetchone()[0]
        print(f"  {m['name']}: {m['role'] or '-'}, {m['agent'] or '?'} via {m['via']}, unread {unread}, last seen {clock(m['seen'])}")
    print("\nTasks")
    for t in tasks:
        extra = f"owner {t['owner']}, since {clock(t['updated'])}" if t["owner"] else ""
        if t["status"] == "todo":
            extra = why_not(con, t, t["assignee"]) or "ready"
            if t["assignee"]:
                extra += f", for {t['assignee']}"
        print(f"  #{t['id']} [{t['status']}] {t['title']}" + (f" ({extra})" if extra else ""))
        if t["note"]:
            print("      " + t["note"].splitlines()[0][:160])


def cmd_show(args):
    con = connect(args.team)
    print(show_task(con, get_task(con, args.id)))


def cmd_close(args):
    con = connect(args.team)
    with write(con):
        if args.me != meta(con, "lead"):
            raise TeamError("only the lead closes the team")
        running = [r["id"] for r in con.execute("SELECT id FROM tasks WHERE status='doing'")]
        if running and not args.force:
            raise TeamError("still running: " + ", ".join(f"#{i}" for i in running) + " (use --force to close anyway)")
        con.execute("UPDATE meta SET value='closed' WHERE key='state'")
        event(con, args.me, "closed team")
    print(f"team {args.team} closed; records stay in {db_path(args.team).parent}")


def cmd_list(_args):
    found = sorted(home().glob("*/team.db"))
    for path in found:
        con = connect(path.parent.name)
        print(f"{path.parent.name} ({meta(con, 'state')}): {meta(con, 'goal')}")
    if not found:
        print(f"no teams under {home()}")


def ints(value):
    return [int(v.lstrip("#")) for v in value.replace(",", " ").split()]


def parser():
    p = argparse.ArgumentParser(description="Roster, task board and mailbox for a team of coding agents.")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name, func, help_text, me=False, text=None):
        s = sub.add_parser(name, help=help_text, description=help_text)
        s.set_defaults(func=func)
        if name != "list":
            s.add_argument("--team", default=os.environ.get("AGENT_TEAM"), required="AGENT_TEAM" not in os.environ)
        if me:
            s.add_argument("--me", required=True, help="your member name")
        if text:
            s.add_argument("--text", default="", required=text == "required", help="text, or - to read stdin")
        return s

    via = ("t3", "cli", "poll")
    s = add("init", cmd_init, "create a team")
    s.add_argument("--goal", required=True)
    s.add_argument("--lead", default="lead", help="the lead's member name")
    s.add_argument("--via", choices=via, default="poll", help="how the lead is reached")
    s.add_argument("--address", default="", help="the lead's T3 thread id or CLI session id")
    s.add_argument("--agent", default="")
    s.add_argument("--max-messages", type=int, default=20, help="limit per member; the lead has none")
    s = add("member", cmd_member, "add a member or change its fields")
    s.add_argument("name")
    for field in ("role", "agent", "address", "cwd"):
        s.add_argument("--" + field)
    s.add_argument("--via", choices=via, help="t3: T3 thread; cli: headless CLI session; poll: runs wait itself")
    s = add("add", cmd_add, "add a task", text="optional")
    s.add_argument("title")
    s.add_argument("--needs", type=ints, default=[], help="task ids that must be done first, e.g. 1,2")
    s.add_argument("--for", dest="assignee", help="reserve for one member")
    s.add_argument("--files", nargs="+", default=[], help="files or directories it will change, from the repository root")
    s = add("claim", cmd_claim, "take the next available task", me=True)
    s.add_argument("id", nargs="?", type=int)
    s = add("done", cmd_done, "finish your task", me=True, text="required")
    s.add_argument("id", type=int)
    s = add("block", cmd_block, "report that your task cannot continue", me=True, text="required")
    s.add_argument("id", type=int)
    s = add("reopen", cmd_reopen, "put a task back to todo (owner or lead)", me=True, text="optional")
    s.add_argument("id", type=int)
    s.add_argument("--for", dest="assignee", help="reserve for another member")
    s = add("cancel", cmd_cancel, "cancel a task (lead)", me=True, text="optional")
    s.add_argument("id", type=int)
    s = add("send", cmd_send, "send a message to a member or to all", me=True, text="required")
    s.add_argument("to")
    s = add("inbox", cmd_inbox, "read new messages", me=True)
    s.add_argument("--peek", action="store_true", help="leave them unread")
    s.add_argument("--all", action="store_true", help="include messages already read")
    s = add("wait", cmd_wait, "block until there is mail or claimable work", me=True)
    s.add_argument("--timeout", type=float, default=50, help="seconds (default 50)")
    s.add_argument("--mail-only", action="store_true")
    s = add("status", cmd_status, "show the whole team")
    s.add_argument("--json", action="store_true")
    s = add("show", cmd_show, "show one task in full")
    s.add_argument("id", type=int)
    s = add("close", cmd_close, "end the team (lead)", me=True)
    s.add_argument("--force", action="store_true")
    add("list", cmd_list, "list teams on this machine")
    return p


def main():
    args = parser().parse_args()
    try:
        return args.func(args) or 0
    except (TeamError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
