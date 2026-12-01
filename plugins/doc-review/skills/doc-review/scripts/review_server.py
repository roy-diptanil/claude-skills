"""Review server: shares a Jupyter notebook or an HTML doc on the network so readers can comment on it.

    python review_server.py analysis.ipynb --port 8790 --host 0.0.0.0   # shared on the VPN / VPC
    python review_server.py design_doc.html --port 8791                 # local only (127.0.0.1)

* Input: a .ipynb (rendered with nbconvert's "lab" template; each notebook cell is commentable) or a .html
  doc, where each <section class="jp-Cell" id="cell-id=X"> (or <header ...>) with an h1-h3 heading is a
  commentable cell. The doc is re-rendered on every page load, so edits show up after a refresh.
* Readers identify themselves by name (self-reported; no login; rely on the network being private). Each
  browser also keeps a random reader id, so two people with the same name stay distinct. Comments,
  replies and "Finish review" rounds carry that identity. Each reader's "Finish review" bundles only their
  own activity since their last round. Reader ids are never sent to other readers.
* Comments + rounds: <doc>.review.json. Reader log (page loads, active time, IP, user agent):
  <doc>.readers.json. Both are written only by this server, under a lock, atomically.
* Admin actions (reply as the agent, change a round's status, read the reader log) are accepted only from
  this machine (127.0.0.1). The agent side is review_agent.py. Stdlib only, plus nbformat + nbconvert
  for notebooks.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


LOCK = threading.Lock()
ADMIN_HOSTS = {"127.0.0.1", "::1"}
ROUND_STATUSES = {"submitted", "received", "in_progress", "addressed"}
MAX_BODY = 1_000_000
MAX_TEXT = 10_000
RID_RE = re.compile(r"^[a-f0-9]{16,64}$")
AGENT_IDS = {"agent", "claude"}   # identity of the review agent; "claude" = files written by older versions


def now() -> str:
    # milliseconds: "newer than the last round" must separate items posted in the same second as a Finish
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.astimezone()   # older entries were written without an offset: local time


class Store:
    def __init__(self, path: str, empty: dict):
        self.path, self.empty = path, empty

    def load(self) -> dict:
        if not os.path.exists(self.path):
            return json.loads(json.dumps(self.empty))
        with open(self.path) as f:
            return json.load(f)

    def save(self, data: dict) -> None:
        tmp = f"{self.path}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)


def pending_items(data: dict, rid: str | None) -> list[dict]:
    """Activity not yet sent in a round. For a reader: their own comments, replies, edits and resolves since
    their last round. For the admin (rid=None): everyone's, since each author's last round."""
    last = {}
    for r in data.get("rounds", []):
        last[r.get("reviewer_id")] = _ts(r["submitted"])
    items = []
    for c in data.get("comments", []):
        base = {"thread": c["id"], "cell_id": c.get("cell_id"), "cell_excerpt": c.get("cell_excerpt", "")}

        def take(who: str | None, at: str | None) -> bool:
            if not at or not who or who in AGENT_IDS or (rid is not None and who != rid):
                return False
            cut = last.get(who)
            return cut is None or _ts(at) > cut

        if take(c.get("author_id"), c.get("created")):
            items.append({**base, "kind": "new comment", "by": c.get("author"), "by_id": c.get("author_id"),
                          "text": c["text"], "at": c["created"]})
        elif take(c.get("author_id"), c.get("edited")):
            items.append({**base, "kind": "edited comment", "by": c.get("author"), "by_id": c.get("author_id"),
                          "text": c["text"], "at": c["edited"]})
        for r in c.get("replies", []):
            if take(r.get("author_id"), r.get("created")):
                items.append({**base, "kind": "reply", "by": r.get("author"), "by_id": r.get("author_id"),
                              "text": r["text"], "at": r["created"]})
        if take(c.get("resolved_by_id"), c.get("resolved_at")):
            items.append({**base, "kind": "resolved" if c.get("resolved") else "reopened", "by": c.get("resolved_by"),
                          "by_id": c.get("resolved_by_id"), "text": "", "at": c["resolved_at"]})
    return sorted(items, key=lambda i: i["at"])


ID_KEYS = {"author_id", "resolved_by_id", "by_id", "reviewer_id"}


def _strip(d: dict) -> dict:
    return {k: v for k, v in d.items() if k not in ID_KEYS}


def _public(c: dict, rid: str | None) -> dict:
    """A comment as a reader sees it: no reader ids, plus whether it is the reader's own."""
    out = _strip(c)
    out["mine"] = bool(rid) and c.get("author_id") == rid
    out["replies"] = [_strip(r) | {"agent": r.get("author_id") in AGENT_IDS} for r in c.get("replies", [])]
    return out


def first_line(cell) -> str:
    return next((ln.strip() for ln in cell.source.splitlines() if ln.strip()), "")[:120]


HTML_CELL_RE = re.compile(r'<(?:section|header)[^>]*\bjp-Cell\b[^>]*\bid="cell-id=([^"]+)"[^>]*>.*?<h[1-3][^>]*>(.*?)</h[1-3]>', re.S)


def html_cells(src: str) -> list[dict]:
    """Cells of a plain HTML document: each <section class="... jp-Cell" id="cell-id=X">, excerpt = its heading."""
    return [{"id": m.group(1), "index": i, "type": "markdown",
             "excerpt": html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(2)))).strip()[:120]}
            for i, m in enumerate(HTML_CELL_RE.finditer(src))]


def render(nb_path: str) -> str:
    if nb_path.endswith(".html"):   # a plain HTML document instead of a notebook
        with open(nb_path, encoding="utf-8") as f:
            body = f.read()
        cells = html_cells(body)
    else:
        import nbformat  # lazy: HTML docs need only the stdlib
        from nbconvert import HTMLExporter

        nb = nbformat.read(nb_path, as_version=4)
        body, _ = HTMLExporter(template_name="lab").from_notebook_node(nb)
        cells = [{"id": c.get("id"), "index": i, "type": c.cell_type, "excerpt": first_line(c)}
                 for i, c in enumerate(nb.cells)]
    boot = (f"<script>window.REVIEW={json.dumps({'cells': cells, 'notebook': os.path.basename(nb_path), 'mtime': os.path.getmtime(nb_path)})};</script>"
            f"<style>{CSS}</style><script>{JS}</script>")
    head, sep, tail = body.rpartition("</body>")   # the last one: a doc's own scripts may contain the string
    return head + boot + sep + tail if sep else body + boot


class Handler(BaseHTTPRequestHandler):
    nb_path: str = ""
    store: Store
    readers: Store

    def log_message(self, fmt, *args):  # quieter log
        print(f"[{datetime.now():%H:%M:%S}] {self.client_address[0]} {self.command} {self.path.split('?')[0]} -> {args[1] if len(args) > 1 else ''}", flush=True)

    @property
    def admin(self) -> bool:
        return self.client_address[0] in ADMIN_HOSTS

    def _send(self, code: int, body: str | bytes, ctype: str = "application/json") -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _err(self, code: int, msg: str) -> None:
        self._send(code, json.dumps({"error": msg}))

    def _json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def _who(self, body: dict) -> tuple[str, str] | None:
        """(name, reader id) from the request; admin may act as the review agent (any coding agent)."""
        w = body.get("reviewer") or {}
        name, rid = str(w.get("name", "")).strip()[:80], str(w.get("id", "")).strip().lower()
        if self.admin and (body.get("agent") or body.get("author") == "claude"):
            return (str(body.get("author") or "agent").strip()[:40] or "agent"), "agent"
        if not name or not RID_RE.match(rid):
            return None
        return name, rid

    def _payload(self, data: dict, rid: str | None) -> str:
        rounds = data.get("rounds", [])
        if not self.admin:
            rounds = [r for r in rounds if r.get("reviewer_id") == rid]
        if self.admin and not rid:
            pending = pending_items(data, None)          # admin: everyone's unsent activity
        else:
            pending = pending_items(data, rid) if rid else []
        comments = data.get("comments", [])
        if not self.admin:   # never send reader ids to the page: the server says which comments are yours
            comments = [_public(c, rid) for c in comments]
            rounds = [{k: v for k, v in r.items() if k != "reviewer_id"} | {"items": [_strip(i) for i in r["items"]]} for r in rounds]
            pending = [_strip(i) for i in pending]
        return json.dumps({"notebook": data.get("notebook"), "comments": comments, "rounds": rounds, "pending": pending})

    def _log_view(self, name: str | None, rid: str | None, heartbeat: bool) -> None:
        with LOCK:
            d = self.readers.load()
            ip, ua = self.client_address[0], (self.headers.get("User-Agent") or "")[:200]
            key = f"{rid or 'anonymous'}|{ip}"
            v = d["visitors"].setdefault(key, {"name": name, "reader_id": rid, "ip": ip, "user_agent": ua,
                                               "first_seen": now(), "last_seen": None, "page_loads": 0, "active_seconds": 0})
            t, prev = now(), _ts(v.get("last_seen"))
            if heartbeat and prev is not None:
                gap = (_ts(t) - prev).total_seconds()
                if gap < 150:            # page open and visible: heartbeats every 60 s
                    v["active_seconds"] = int(v["active_seconds"] + gap)
            else:
                v["page_loads"] += 1
            v.update(last_seen=t, name=name or v.get("name"), user_agent=ua)
            self.readers.save(d)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            if not self.admin:
                self._log_view(None, None, heartbeat=False)   # every load, even before the reader identifies
            try:
                self._send(200, render(self.nb_path), "text/html")
            except Exception as e:  # show render errors instead of a blank page
                self._send(500, f"<pre>Failed to render notebook:\n{html.escape(repr(e))}</pre>", "text/html")
        elif u.path in ("/api/comments", "/api/reviews"):
            with LOCK:
                self._send(200, self._payload(self.store.load(), (q.get("rid") or "").lower() or None))
        elif u.path == "/api/version":
            self._send(200, json.dumps({"mtime": os.path.getmtime(self.nb_path)}))
        elif u.path == "/api/readers":
            if not self.admin:
                return self._err(403, "admin only")
            with LOCK:
                self._send(200, json.dumps(self.readers.load()))
        else:
            self._err(404, "not found")

    def do_POST(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        try:
            body = self._json()
        except ValueError as e:
            return self._err(400, str(e))
        who = self._who(body)
        if parts == ["api", "view"]:
            if who and who[1] not in AGENT_IDS:
                self._log_view(who[0], who[1], heartbeat=bool(body.get("heartbeat")))
            return self._send(200, "{}")
        with LOCK:
            data = self.store.load()
            data["notebook"] = os.path.basename(self.nb_path)
            comments = data.setdefault("comments", [])
            rounds = data.setdefault("rounds", [])
            if parts == ["api", "reviews", "finish"]:
                if who is None or who[1] in AGENT_IDS:
                    return self._err(400, "tell us your name first")
                items, note = pending_items(data, who[1]), (body.get("note") or "").strip()[:MAX_TEXT]
                if not items and not note:
                    return self._err(400, "nothing new to send: add a comment or an overall note")
                rounds.append({"n": len(rounds) + 1, "reviewer": who[0], "reviewer_id": who[1], "submitted": now(),
                               "note": note, "items": items, "status": "submitted", "summary": "", "updated": now()})
            elif len(parts) == 4 and parts[:2] == ["api", "reviews"] and parts[3] == "status":
                if not self.admin:
                    return self._err(403, "admin only")
                r = next((x for x in rounds if str(x["n"]) == parts[2]), None)
                if r is None:
                    return self._err(404, "no such round")
                if body.get("status") not in ROUND_STATUSES:
                    return self._err(400, f"status must be one of {sorted(ROUND_STATUSES)}")
                r["status"], r["updated"] = body["status"], now()
                if body.get("summary"):
                    r["summary"] = body["summary"].strip()[:MAX_TEXT]
            elif parts == ["api", "comments"]:
                if who is None:
                    return self._err(400, "tell us your name first")
                text = (body.get("text") or "").strip()[:MAX_TEXT]
                if not text:
                    return self._err(400, "empty comment")
                comments.append({"id": uuid.uuid4().hex[:10], "cell_id": body.get("cell_id"), "cell_index": body.get("cell_index"),
                                 "cell_excerpt": str(body.get("cell_excerpt", ""))[:200], "quote": (body.get("quote") or "").strip()[:2000],
                                 "text": text, "author": who[0], "author_id": who[1], "created": now(),
                                 "resolved": False, "replies": []})
            elif len(parts) == 4 and parts[:2] == ["api", "comments"]:
                if who is None:
                    return self._err(400, "tell us your name first")
                c = next((x for x in comments if x["id"] == parts[2]), None)
                if c is None:
                    return self._err(404, "no such comment")
                action, own = parts[3], self.admin or c.get("author_id") == who[1]
                if action == "reply":
                    text = (body.get("text") or "").strip()[:MAX_TEXT]
                    if not text:
                        return self._err(400, "empty reply")
                    c["replies"].append({"author": who[0], "author_id": who[1], "text": text, "created": now(),
                                         **({"agent": True} if who[1] in AGENT_IDS else {})})
                elif action == "resolve":
                    c["resolved"] = bool(body.get("resolved", True))
                    if who[1] not in AGENT_IDS:
                        c["resolved_at"], c["resolved_by"], c["resolved_by_id"] = now(), who[0], who[1]
                elif action == "edit":
                    if not own:
                        return self._err(403, "only the author can edit this comment")
                    c["text"] = ((body.get("text") or c["text"]).strip())[:MAX_TEXT]
                    c["edited"] = now()
                elif action == "delete":
                    if not own:
                        return self._err(403, "only the author can delete this comment")
                    comments.remove(c)
                else:
                    return self._err(400, f"unknown action {action}")
            else:
                return self._err(404, "not found")
            self.store.save(data)
            self._send(200, self._payload(data, who[1] if who and who[1] not in AGENT_IDS else None))


CSS = r"""
/* One light theme, always: the notebook HTML (nbconvert "lab" light theme) is white regardless of the
   OS setting, so the review UI must not switch to light-on-dark colors under prefers-color-scheme: dark. */
:root { color-scheme: light; --rv-accent:#b45309; --rv-bg:#fffbeb; --rv-border:#f3d58a; --rv-ink:#1f1f1f; --rv-ink2:#5c5c5c;
  --rv-agent:#eef4ff; --rv-agent-b:#b9cff5; --rv-surface:#ffffff; }
html, body { background: var(--rv-surface) !important; color: var(--rv-ink); }
body { padding-top: 52px !important; }
#rv-bar, #rv-bar *, .rv-threads, .rv-threads * { color: var(--rv-ink); }
#rv-bar .rv-btn.primary, .rv-threads .rv-btn.primary, #rv-sel { color: #fff; }
.rv-meta, .rv-quote, #rv-bar a { color: var(--rv-ink2) !important; }
#rv-bar { position: fixed; top: 0; left: 0; right: 0; z-index: 1000; display: flex; gap: 14px; align-items: center;
  padding: 10px 18px; background: var(--rv-surface); border-bottom: 1px solid var(--rv-border);
  font: 13px/1.3 system-ui, sans-serif; color: var(--rv-ink); }
#rv-bar b { font-size: 14px; } #rv-bar .sp { flex: 1; } #rv-bar label { cursor: pointer; user-select: none; }
#rv-bar button, .rv-btn { font: 12px system-ui, sans-serif; padding: 3px 9px; border-radius: 6px; border: 1px solid var(--rv-border);
  background: var(--rv-bg); color: var(--rv-ink); cursor: pointer; }
#rv-bar button:hover, .rv-btn:hover { border-color: var(--rv-accent); }
.rv-btn.primary { background: var(--rv-accent); color: #fff; border-color: var(--rv-accent); }
#rv-banner { display: none; background: #dbeafe; color: #1e3a8a; padding: 6px 18px; position: fixed; top: 44px; left: 0; right: 0; z-index: 999;
  font: 13px system-ui, sans-serif; }
.jp-Cell { position: relative; }
.rv-add { position: absolute; right: -4px; top: 4px; opacity: 0; transition: opacity .12s; z-index: 5; }
.jp-Cell:hover > .rv-add, .rv-add:focus { opacity: 1; }
.rv-threads { margin: 4px 0 10px 0; padding-left: var(--jp-cell-prompt-width, 64px); font: 13px/1.45 system-ui, sans-serif; color: var(--rv-ink); }
.rv-thread { background: var(--rv-bg); border: 1px solid var(--rv-border); border-left: 4px solid var(--rv-accent); border-radius: 6px;
  padding: 8px 12px; margin: 6px 0; max-width: 900px; }
.rv-thread.resolved { opacity: .6; border-left-color: #16a34a; }
.rv-thread.resolved.hidden { display: none; }
.rv-quote { border-left: 3px solid var(--rv-ink2); padding: 2px 8px; margin: 2px 0 6px; color: var(--rv-ink2); white-space: pre-wrap;
  font-family: var(--jp-code-font-family, monospace); font-size: 12px; max-height: 6em; overflow: auto; }
.rv-meta { color: var(--rv-ink2); font-size: 11.5px; margin-bottom: 2px; }
.rv-text { white-space: pre-wrap; }
.rv-reply { margin: 6px 0 0 14px; padding: 6px 10px; border-radius: 6px; background: rgba(0,0,0,.03); }
.rv-reply.agent { background: var(--rv-agent); border: 1px solid var(--rv-agent-b); }
.rv-actions { margin-top: 6px; display: flex; gap: 6px; }
.rv-form textarea { width: 100%; min-height: 64px; box-sizing: border-box; font: 13px/1.4 system-ui, sans-serif; padding: 6px;
  border: 1px solid var(--rv-border); border-radius: 6px; background: var(--rv-surface); color: var(--rv-ink); }
#rv-sel { position: absolute; display: none; z-index: 1001; }
body.rv-hide-code .jp-CodeCell .jp-Cell-inputWrapper { display: none; }
#rv-orphans { margin: 10px 0 0; }
/* Finish review */
#rv-bar #rv-finish { font: 600 14px system-ui, sans-serif; padding: 7px 18px; border-radius: 8px; background: var(--rv-accent);
  border-color: var(--rv-accent); color: #fff; }
#rv-bar #rv-finish:hover { filter: brightness(1.08); }
#rv-bar #rv-finish .n { display: inline-block; min-width: 18px; margin-left: 6px; padding: 0 6px; border-radius: 9px;
  background: rgba(255,255,255,.25); color: #fff; font-size: 12px; }
#rv-round { font-size: 12px; padding: 3px 9px; border-radius: 999px; border: 1px solid var(--rv-agent-b); background: var(--rv-agent); }
#rv-round:empty { display: none; }
#rv-round.addressed { border-color: #86efac; background: #f0fdf4; cursor: pointer; }
#rv-me { font-size: 12px; } #rv-me a { cursor: pointer; text-decoration: underline; }
.rv-unsent { display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 9px; font-size: 10.5px; font-weight: 600;
  color: var(--rv-accent) !important; border: 1px solid var(--rv-accent); }
.rv-modal { position: fixed; inset: 0; z-index: 2000; display: none; align-items: flex-start; justify-content: center;
  background: rgba(15,23,42,.35); padding-top: 80px; }
.rv-modal .box { width: min(720px, calc(100vw - 32px)); max-height: calc(100vh - 140px); overflow: auto; background: var(--rv-surface);
  color: var(--rv-ink); border-radius: 10px; box-shadow: 0 12px 40px rgba(0,0,0,.25); padding: 18px 20px; font: 13px/1.45 system-ui, sans-serif; }
.rv-modal h3 { margin: 0 0 4px; font-size: 17px; color: var(--rv-ink); }
.rv-modal .items { margin: 10px 0; padding: 0; list-style: none; }
.rv-modal .items li { padding: 6px 8px; border-bottom: 1px solid #eee; color: var(--rv-ink); }
.rv-modal .kind { font-size: 11px; font-weight: 600; text-transform: uppercase; color: var(--rv-accent); margin-right: 6px; }
.rv-modal textarea, .rv-modal input { width: 100%; box-sizing: border-box; font: 13px/1.4 system-ui, sans-serif; padding: 8px;
  border: 1px solid var(--rv-border); border-radius: 6px; background: var(--rv-surface); color: var(--rv-ink); }
.rv-modal textarea { min-height: 90px; }
.rv-modal label { display: block; margin: 10px 0 4px; color: var(--rv-ink); font-weight: 600; }
.rv-modal .err { color: #b91c1c; min-height: 1.2em; margin-top: 6px; }
.rv-modal .rv-actions { justify-content: flex-end; margin-top: 12px; }
.rv-modal .rv-btn.primary { font-size: 14px; padding: 6px 16px; }
#rv-summary { display: none; margin: 8px 18px 0; padding: 10px 14px; border-radius: 8px; border: 1px solid #86efac; background: #f0fdf4;
  font: 13px/1.45 system-ui, sans-serif; color: var(--rv-ink); white-space: pre-wrap; max-width: 960px; }
#rv-summary .rv-btn { float: right; margin-left: 10px; }
"""

JS = r"""
(() => {
  const R = window.REVIEW; let DATA = {comments: [], rounds: [], pending: []}; let editing = 0; let selCtx = null;
  const esc = s => (s || "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
  const fmt = t => { try { return new Date(t).toLocaleString(); } catch (e) { return t; } };
  const store = {get: k => { try { return localStorage.getItem(k); } catch (e) { return null; } },
                 set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} }};
  const newId = () => { const a = new Uint8Array(16); crypto.getRandomValues(a); return [...a].map(x => x.toString(16).padStart(2, "0")).join(""); };
  let ME = null; try { ME = JSON.parse(store.get("rv-who") || "null"); } catch (e) { ME = null; }
  if (ME && !ME.id) ME = null;
  const api = async (path, body) => {
    const opts = body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({...body, reviewer: ME})} : {};
    const r = await fetch(path, opts);
    if (!r.ok) { let m = await r.text(); try { m = JSON.parse(m).error; } catch (e) {} alert(m); throw new Error(r.status); }
    return r.json();
  };
  const listUrl = () => "/api/comments" + (ME ? "?rid=" + encodeURIComponent(ME.id) : "");
  const byId = Object.fromEntries(R.cells.map(c => [c.id, c]));
  const byExcerpt = {}; R.cells.forEach(c => { (byExcerpt[c.excerpt] = byExcerpt[c.excerpt] || []).push(c); });
  const cellEls = {};
  document.querySelectorAll(".jp-Cell").forEach(el => {
    const id = (el.id || "").replace(/^cell-id=/, ""); if (id && byId[id] && !cellEls[id]) cellEls[id] = el;
  });

  // top bar
  const bar = document.createElement("div"); bar.id = "rv-bar";
  bar.innerHTML = `<b>Review: ${esc(R.notebook)}</b><span id="rv-count"></span><span class="sp"></span>
    <span id="rv-me"></span>
    <label><input type="checkbox" id="rv-hide-code"> hide code</label>
    <label><input type="checkbox" id="rv-show-res"> show resolved</label>
    <button id="rv-next" title="Jump to the next open comment">next open ↓</button>
    <span id="rv-round" title=""></span>
    <button id="rv-finish" title="Send your comments since your last round">Finish review<span class="n">0</span></button>`;
  document.body.prepend(bar);
  const summary = document.createElement("div"); summary.id = "rv-summary"; bar.after(summary);
  const banner = document.createElement("div"); banner.id = "rv-banner";
  banner.innerHTML = `The notebook was updated. <a href="/" style="font-weight:600">Reload</a> to see the new version (comments are kept).`;
  document.body.prepend(banner);
  const mkModal = (id, inner) => { const m = document.createElement("div"); m.id = id; m.className = "rv-modal";
    m.innerHTML = `<div class="box">${inner}</div>`; document.body.append(m); return m; };
  const finishModal = mkModal("rv-modal", `<h3>Finish review</h3>
    <div class="rv-meta" id="rv-m-sub"></div><ul class="items" id="rv-m-items"></ul>
    <label for="rv-m-note">Overall note (optional)</label>
    <textarea id="rv-m-note" placeholder="Anything not tied to a cell: overall take, priorities, open questions."></textarea>
    <div class="rv-actions"><button class="rv-btn" id="rv-m-cancel">cancel</button><button class="rv-btn primary" id="rv-m-send">Send review</button></div>`);
  const whoModal = mkModal("rv-who", `<h3>Who's reading?</h3>
    <div class="rv-meta">Your name is shown on your comments, and visits are logged for the notebook's author.</div>
    <label for="rv-w-name">Name</label><input id="rv-w-name" autocomplete="name">
    <div class="err" id="rv-w-err"></div>
    <div class="rv-actions"><button class="rv-btn primary" id="rv-w-ok">Continue</button></div>`);

  const hc = document.getElementById("rv-hide-code"), sr = document.getElementById("rv-show-res");
  hc.checked = store.get("rv-hide-code") === "1"; sr.checked = store.get("rv-show-res") === "1";
  const applyToggles = () => { document.body.classList.toggle("rv-hide-code", hc.checked);
    store.set("rv-hide-code", hc.checked ? "1" : "0"); store.set("rv-show-res", sr.checked ? "1" : "0"); draw(); };
  hc.onchange = applyToggles; sr.onchange = applyToggles;
  let nextIdx = 0;
  document.getElementById("rv-next").onclick = () => {
    const open = [...document.querySelectorAll(".rv-thread:not(.resolved)")]; if (!open.length) return;
    const el = open[nextIdx++ % open.length]; el.scrollIntoView({behavior: "smooth", block: "center"});
    el.animate([{outline: "3px solid #b45309"}, {outline: "3px solid transparent"}], {duration: 1200});
  };

  // identity
  function drawMe() {
    document.getElementById("rv-me").innerHTML = ME ? `You: ${esc(ME.name)} · <a id="rv-me-change">change</a>` : "";
    const ch = document.getElementById("rv-me-change"); if (ch) ch.onclick = () => askWho();
  }
  function askWho() {
    editing++; whoModal.style.display = "flex";
    const n = document.getElementById("rv-w-name"), err = document.getElementById("rv-w-err");
    n.value = ME ? ME.name : ""; n.focus();
    const ok = async () => {
      const name = n.value.trim();
      if (!name) { err.textContent = "Please enter your name."; return; }
      ME = {name, id: ME ? ME.id : newId()}; store.set("rv-who", JSON.stringify(ME));
      whoModal.style.display = "none"; editing = Math.max(0, editing - 1); drawMe();
      await view(false); await refresh();
    };
    document.getElementById("rv-w-ok").onclick = ok;
    whoModal.onkeydown = ev => { if (ev.key === "Enter") ok(); };
  }
  const view = async hb => { if (!ME) return; try { await fetch("/api/view", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({reviewer: ME, heartbeat: hb})}); } catch (e) {} };
  const needMe = () => { if (!ME) { askWho(); return false; } return true; };

  // per-cell containers + add buttons
  Object.entries(cellEls).forEach(([id, el]) => {
    const b = document.createElement("button"); b.className = "rv-btn rv-add"; b.textContent = "+ comment";
    b.onclick = e => { e.stopPropagation(); if (needMe()) openForm(id, ""); };
    el.prepend(b);
    const t = document.createElement("div"); t.className = "rv-threads"; t.dataset.cell = id;
    el.after(t);
  });
  const orphanBox = document.createElement("div"); orphanBox.id = "rv-orphans"; orphanBox.className = "rv-threads";
  (document.querySelector(".jp-Notebook") || document.body).prepend(orphanBox);

  function resolveCell(c) {
    if (c.cell_id && cellEls[c.cell_id]) return c.cell_id;
    const m = byExcerpt[c.cell_excerpt]; if (m && m.length === 1 && cellEls[m[0].id]) return m[0].id;
    return null;
  }
  const mine = c => !!c.mine;   // computed by the server; reader ids are never sent to the page
  function threadHTML(c) {
    const replies = (c.replies || []).map(r => `<div class="rv-reply ${r.agent ? "agent" : ""}">
      <div class="rv-meta">${esc(r.author)} · ${fmt(r.created)}</div><div class="rv-text">${esc(r.text)}</div></div>`).join("");
    return `<div class="rv-thread ${c.resolved ? "resolved" + (sr.checked ? "" : " hidden") : ""}" data-id="${c.id}">
      ${c.quote ? `<div class="rv-quote">${esc(c.quote)}</div>` : ""}
      <div class="rv-meta">${esc(c.author)} · ${fmt(c.created)}${c.edited ? " (edited)" : ""}${c.resolved ? " · resolved" + (c.resolved_by ? " by " + esc(c.resolved_by) : "") : ""}</div>
      <div class="rv-text">${esc(c.text)}</div>${replies}
      <div class="rv-actions"><button class="rv-btn" data-a="reply">reply</button>
        <button class="rv-btn" data-a="resolve">${c.resolved ? "reopen" : "resolve"}</button>
        ${mine(c) ? `<button class="rv-btn" data-a="edit">edit</button><button class="rv-btn" data-a="delete">delete</button>` : ""}</div></div>`;
  }
  function draw() {
    if (editing) return;
    document.querySelectorAll(".rv-threads").forEach(t => t.innerHTML = "");
    const orphans = [];
    DATA.comments.forEach(c => {
      const id = resolveCell(c);
      if (id) document.querySelector(`.rv-threads[data-cell="${CSS.escape(id)}"]`).insertAdjacentHTML("beforeend", threadHTML(c));
      else orphans.push(c);
    });
    if (orphans.length) orphanBox.innerHTML = `<div class="rv-meta" style="font-weight:600">Comments on cells no longer in the notebook</div>` +
      orphans.map(c => `<div class="rv-meta">was: ${esc(c.cell_excerpt)}</div>` + threadHTML(c)).join("");
    const open = DATA.comments.filter(c => !c.resolved).length;
    document.getElementById("rv-count").textContent = `${open} open · ${DATA.comments.length - open} resolved`;
    drawRound();
  }
  // ---- Finish review: each reader's rounds
  const KIND = {"new comment": "new", "edited comment": "edited", "reply": "reply", "resolved": "resolved", "reopened": "reopened"};
  function drawRound() {
    const pend = DATA.pending || [], rounds = DATA.rounds || [];
    document.querySelector("#rv-finish .n").textContent = pend.length;
    const unsent = new Set(pend.map(p => p.thread));
    document.querySelectorAll(".rv-thread").forEach(t => {
      if (unsent.has(t.dataset.id)) t.querySelector(".rv-meta").insertAdjacentHTML("beforeend", `<span class="rv-unsent">not sent yet</span>`);
    });
    const pill = document.getElementById("rv-round"), last = rounds[rounds.length - 1];
    pill.className = ""; pill.textContent = ""; summary.style.display = "none";
    if (!last) return;
    const t = new Date(last.updated || last.submitted).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    if (last.status === "submitted") pill.textContent = `Review ${rounds.length} sent · ${t}`;
    else if (last.status === "received") pill.textContent = `Review ${rounds.length} received · thank you`;
    else if (last.status === "in_progress") pill.textContent = `Your review ${rounds.length} is being addressed`;
    else {
      pill.textContent = `Review ${rounds.length} addressed · ${t}`; pill.className = "addressed"; pill.title = "Show the response";
      if (last.summary && store.get("rv-summary-seen") !== String(last.n)) showSummary(last, rounds.length);
    }
  }
  function showSummary(r, k) {
    summary.innerHTML = `<button class="rv-btn" id="rv-sum-x">dismiss</button><b>Response to your review ${k}:</b> ${esc(r.summary || "(no summary)")}`;
    summary.style.display = "block";
    document.getElementById("rv-sum-x").onclick = () => { summary.style.display = "none"; store.set("rv-summary-seen", String(r.n)); };
  }
  document.getElementById("rv-round").onclick = () => { const rs = DATA.rounds || [], r = rs[rs.length - 1];
    if (r && r.status === "addressed") showSummary(r, rs.length); };
  document.getElementById("rv-finish").onclick = () => {
    if (!needMe()) return;
    const pend = DATA.pending || [];
    document.getElementById("rv-m-sub").textContent = pend.length
      ? `${pend.length} item${pend.length > 1 ? "s" : ""} since your last review will be sent:`
      : "Nothing new since your last review. You can still send an overall note.";
    document.getElementById("rv-m-items").innerHTML = pend.map(p => `<li><span class="kind">${KIND[p.kind] || esc(p.kind)}</span>` +
      `${esc((p.text || "").slice(0, 160))}${(p.text || "").length > 160 ? "…" : ""}<div class="rv-meta">on: ${esc(p.cell_excerpt)}</div></li>`).join("");
    finishModal.style.display = "flex"; editing++; document.getElementById("rv-m-note").focus();
  };
  const closeModal = () => { finishModal.style.display = "none"; editing = Math.max(0, editing - 1); draw(); };
  document.getElementById("rv-m-cancel").onclick = closeModal;
  finishModal.onclick = e => { if (e.target === finishModal) closeModal(); };
  document.getElementById("rv-m-send").onclick = async () => {
    const note = document.getElementById("rv-m-note").value.trim();
    if (!(DATA.pending || []).length && !note) { alert("Nothing to send: add a comment or an overall note."); return; }
    DATA = await api("/api/reviews/finish", {note});
    document.getElementById("rv-m-note").value = ""; closeModal();
  };
  document.addEventListener("keydown", e => { if (e.key === "Escape" && finishModal.style.display === "flex") closeModal(); });

  document.addEventListener("click", async e => {
    const b = e.target.closest(".rv-thread .rv-btn"); if (!b) return;
    if (!needMe()) return;
    const th = b.closest(".rv-thread"), id = th.dataset.id, c = DATA.comments.find(x => x.id === id), a = b.dataset.a;
    if (a === "resolve") { DATA = await api(`/api/comments/${id}/resolve`, {resolved: !c.resolved}); draw(); }
    else if (a === "delete") { if (confirm("Delete this comment thread?")) { DATA = await api(`/api/comments/${id}/delete`, {}); draw(); } }
    else if (a === "reply" || a === "edit") {
      inlineForm(th.querySelector(".rv-actions"), a === "edit" ? c.text : "", async text => {
        DATA = await api(`/api/comments/${id}/${a}`, {text}); });
    }
  });
  function inlineForm(anchor, initial, onSave) {
    editing++;
    const f = document.createElement("div"); f.className = "rv-form";
    f.innerHTML = `<textarea placeholder="Write a comment… (Ctrl/⌘+Enter to save, Esc to cancel)"></textarea>
      <div class="rv-actions"><button class="rv-btn primary">save</button><button class="rv-btn">cancel</button></div>`;
    anchor.after(f); const ta = f.querySelector("textarea"); ta.value = initial; ta.focus();
    const close = () => { f.remove(); editing--; draw(); };
    const save = async () => { const v = ta.value.trim(); if (!v) return; await onSave(v); close(); };
    f.querySelector(".primary").onclick = save; f.querySelectorAll(".rv-btn")[1].onclick = close;
    ta.onkeydown = e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) save(); if (e.key === "Escape") close(); };
  }
  function openForm(cellId, quote) {
    const box = document.querySelector(`.rv-threads[data-cell="${CSS.escape(cellId)}"]`);
    const holder = document.createElement("div"); box.prepend(holder);
    if (quote) holder.innerHTML = `<div class="rv-quote">${esc(quote)}</div>`;
    const cell = byId[cellId];
    inlineForm(holder, "", async text => {
      DATA = await api("/api/comments", {cell_id: cellId, cell_index: cell.index, cell_excerpt: cell.excerpt, quote, text}); });
    const orig = holder.nextSibling; const obs = new MutationObserver(() => { if (!box.contains(orig)) { holder.remove(); obs.disconnect(); } });
    obs.observe(box, {childList: true});
    box.scrollIntoView({behavior: "smooth", block: "nearest"});
  }

  // comment on a text selection
  const selBtn = document.createElement("button"); selBtn.id = "rv-sel"; selBtn.className = "rv-btn primary"; selBtn.textContent = "comment on selection";
  document.body.append(selBtn);
  document.addEventListener("mouseup", e => {
    if (e.target.closest("#rv-sel, .rv-threads, #rv-bar, .rv-modal")) return;
    setTimeout(() => {
      const s = window.getSelection(), txt = s ? s.toString().trim() : "";
      const node = s && s.anchorNode ? (s.anchorNode.nodeType === 1 ? s.anchorNode : s.anchorNode.parentElement) : null;
      const cellEl = node ? node.closest(".jp-Cell") : null;
      const id = cellEl ? (cellEl.id || "").replace(/^cell-id=/, "") : null;
      if (!txt || !id || !cellEls[id]) { selBtn.style.display = "none"; selCtx = null; return; }
      const rect = s.getRangeAt(0).getBoundingClientRect();
      selBtn.style.display = "block"; selCtx = {id, txt};
      // keep the button on screen: a selection ending at the right edge would push it out of view
      const maxLeft = window.scrollX + document.documentElement.clientWidth - selBtn.offsetWidth - 8;
      selBtn.style.left = `${Math.max(window.scrollX + 8, Math.min(window.scrollX + rect.right + 6, maxLeft))}px`;
      selBtn.style.top = `${window.scrollY + rect.bottom + 4}px`;
    }, 0);
  });
  selBtn.onmousedown = e => e.preventDefault();
  selBtn.onclick = () => { if (selCtx && needMe()) openForm(selCtx.id, selCtx.txt); selBtn.style.display = "none"; window.getSelection().removeAllRanges(); };

  async function refresh() { if (editing) return; DATA = await api(listUrl()); draw();
    const v = await api("/api/version"); if (v.mtime !== R.mtime) banner.style.display = "block"; }
  drawMe(); applyToggles(); refresh(); setInterval(refresh, 10000);
  if (ME) view(false); else askWho();
  setInterval(() => { if (document.visibilityState === "visible") view(true); }, 60000);
})();
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("notebook")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to share on the network")
    args = ap.parse_args()
    nb_path = os.path.abspath(args.notebook)
    stem = os.path.splitext(nb_path)[0]
    Handler.nb_path = nb_path
    Handler.store = Store(stem + ".review.json", {"notebook": os.path.basename(nb_path), "comments": [], "rounds": []})
    Handler.readers = Store(stem + ".readers.json", {"visitors": {}})
    render(nb_path)  # fail fast if the notebook doesn't render
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Reviewing {nb_path}\n  comments -> {Handler.store.path}\n  readers  -> {Handler.readers.path}\n"
          f"  serving on http://{args.host}:{args.port}/", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
