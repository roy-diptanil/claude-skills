"""Agent side of the review loop (talks to review_server.py over HTTP from the same machine; never edits the JSON).

    python review_agent.py wait              # block until any reader clicks "Finish review"; print that round's digest
    python review_agent.py receive N         # file round N into the inbox (markdown) and mark it "received"
    python review_agent.py inbox             # rounds received but not yet addressed
    python review_agent.py show [N]          # digest of round N (default: oldest not addressed)
    python review_agent.py start N           # mark round N in progress
    python review_agent.py reply ID -        # reply to thread ID as the agent; text from stdin (or as an argument)
    python review_agent.py done N -          # mark round N addressed with a summary (stdin or argument)
    python review_agent.py status            # all rounds + unsent activity
    python review_agent.py readers           # who opened the page (self-reported name, reader id, IP, loads, active time)

--url defaults to $REVIEW_URL or http://127.0.0.1:8790 (--port N is a shortcut for http://127.0.0.1:N).
--inbox defaults to <doc name>.review_inbox.md in the current directory.
--as sets the name replies are shown under (default $REVIEW_AGENT_NAME or "agent"), e.g. --as claude or --as codex.
Stdlib only; any coding agent (or a person) can run it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request



def call(url: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{e.code}: {e.read().decode()}")


def text_arg(v: str) -> str:
    t = sys.stdin.read() if v == "-" else v
    if not t.strip():
        sys.exit("empty text")
    return t.strip()


def digest(data: dict, r: dict) -> str:
    threads = {c["id"]: c for c in data.get("comments", [])}
    out = [f"# Review round {r['n']} from {r.get('reviewer')} [reader {str(r.get('reviewer_id'))[:8]}] ({r['status']}), "
           f"submitted {r['submitted']}, {len(r['items'])} item(s)"]
    if r.get("note"):
        out += ["", "## Overall note", r["note"]]
    for tid in dict.fromkeys(i["thread"] for i in r["items"]):
        kinds = ", ".join(i["kind"] for i in r["items"] if i["thread"] == tid)
        c = threads.get(tid)
        if c is None:
            out += ["", f"## thread {tid} [{kinds}] (deleted since)"]
            continue
        out += ["", f"## thread {tid} [{kinds}]{' (resolved)' if c.get('resolved') else ''}",
                f"cell_id: {c.get('cell_id')} | cell starts: {c.get('cell_excerpt', '')!r}"]
        if c.get("quote"):
            out.append("selected text: " + c["quote"].replace("\n", " / "))
        out.append(f"- {c.get('author')} ({c['created']}): {c['text']}")
        for rep in c.get("replies", []):
            new = any(i["thread"] == tid and i["kind"] == "reply" and i["text"] == rep["text"] for i in r["items"])
            out.append(f"- {rep['author']} ({rep['created']}){' [NEW]' if new else ''}: {rep['text']}")
    return "\n".join(out)


def pick(data: dict, n: int | None) -> dict:
    rounds = data.get("rounds", [])
    if not rounds:
        sys.exit("no review rounds yet")
    if n is not None:
        return next((x for x in rounds if x["n"] == n), None) or sys.exit(f"no round {n}")
    return next((x for x in rounds if x["status"] != "addressed"), rounds[-1])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("REVIEW_URL", "http://127.0.0.1:8790"))
    ap.add_argument("--port", type=int, help="shortcut for --url http://127.0.0.1:PORT")
    ap.add_argument("--inbox", default=None, help="markdown file rounds are filed into")
    ap.add_argument("--as", dest="agent_name", default=os.environ.get("REVIEW_AGENT_NAME", "agent"),
                    help="name the agent's replies are shown under")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("wait"); w.add_argument("--interval", type=float, default=5.0)
    rc = sub.add_parser("receive"); rc.add_argument("n", type=int)
    sub.add_parser("inbox")
    s = sub.add_parser("show"); s.add_argument("n", type=int, nargs="?")
    st = sub.add_parser("start"); st.add_argument("n", type=int)
    rp = sub.add_parser("reply"); rp.add_argument("thread"); rp.add_argument("text")
    dn = sub.add_parser("done"); dn.add_argument("n", type=int); dn.add_argument("summary")
    sub.add_parser("status")
    sub.add_parser("readers")
    a = ap.parse_args()
    if a.port:
        a.url = f"http://127.0.0.1:{a.port}"

    if a.cmd == "wait":
        while True:
            try:
                data = call(a.url, "/api/reviews")
                todo = [r for r in data.get("rounds", []) if r["status"] == "submitted"]
                if todo:
                    print(digest(data, todo[0]), flush=True)
                    return
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass  # server restarting: keep waiting
            time.sleep(a.interval)
    if a.cmd == "readers":
        v = call(a.url, "/api/readers")["visitors"]
        rows = sorted(v.values(), key=lambda x: x.get("last_seen") or "", reverse=True)
        for x in rows:
            print(f"{(x.get('name') or '(not identified)'):28s} reader {(x.get('reader_id') or '')[:8]:8s} {x['ip']:15s} loads {x['page_loads']:3d} "
                  f"active {x['active_seconds'] // 60:4d} min | first {x['first_seen'][:16]} | last {(x.get('last_seen') or '')[:16]}")
        return
    data = call(a.url, "/api/reviews")
    if a.inbox is None:
        a.inbox = os.path.abspath(os.path.splitext(data.get("notebook") or "review")[0] + ".review_inbox.md")
    if a.cmd == "receive":
        r = pick(data, a.n)
        with open(a.inbox, "a") as f:
            f.write(digest(data, r) + "\n\n---\n\n")
        call(a.url, f"/api/reviews/{a.n}/status", {"status": "received"})
        print(f"round {a.n} filed to {a.inbox} and marked received")
    elif a.cmd == "inbox":
        todo = [r for r in data.get("rounds", []) if r["status"] in ("submitted", "received", "in_progress")]
        for r in todo:
            print(f"round {r['n']}: {r['status']} | {r.get('reviewer')} | {len(r['items'])} items | note: {'yes' if r.get('note') else 'no'} | {r['submitted'][:16]}")
        print(f"{len(todo)} round(s) not yet addressed; unsent activity on the page: {len(data.get('pending', []))}")
    elif a.cmd == "show":
        print(digest(data, pick(data, a.n)))
    elif a.cmd == "start":
        call(a.url, f"/api/reviews/{a.n}/status", {"status": "in_progress"})
        print(f"round {a.n}: in progress")
    elif a.cmd == "reply":
        call(a.url, f"/api/comments/{a.thread}/reply", {"text": text_arg(a.text), "author": a.agent_name, "agent": True})
        print(f"replied to {a.thread}")
    elif a.cmd == "done":
        call(a.url, f"/api/reviews/{a.n}/status", {"status": "addressed", "summary": text_arg(a.summary)})
        print(f"round {a.n}: addressed")
    elif a.cmd == "status":
        for r in data.get("rounds", []):
            print(f"round {r['n']}: {r['status']} | {r.get('reviewer')} | {len(r['items'])} items | submitted {r['submitted']}")
        print(f"unsent activity (all readers): {len(data.get('pending', []))}")


if __name__ == "__main__":
    main()
