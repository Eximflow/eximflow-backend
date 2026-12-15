#!/usr/bin/env python3
"""toka: command line for the EximFlow ticket board (https://toka.magicagents.online).

Replaces `gh issue ...` for EximFlow tickets. Standard library only.

  toka login                          sign in once in the browser (token: ~/.config/toka/token.json)
  toka view REF [--comments]          print a ticket (REF = EF-123, or the old BE#123 / FE#54)
  toka comment REF TEXT|-             add a comment (markdown text, or - to read stdin)
  toka move REF COLUMN                Backlog | Needs spec | Blocked | Ready | In progress | PR open | Done | Canceled
  toka label REF [--add a,b] [--remove c]
  toka ready [--limit N]              tickets in Ready (agent-ready), epics excluded, highest priority first
  toka find TEXT                      search tickets by title or identifier
  toka new --title T [--body-file F|-] [--column Ready] [--labels a,b] [--type Task] [--parent REF]

Old GitHub numbers resolve through docs/agents/toka_map.json (BE#1133 -> EF-1013).
Every write carries an idempotency key; a retry after a timeout never duplicates.
"""
import argparse, base64, hashlib, http.server, json, os, re, secrets, sys, time
import urllib.error, urllib.parse, urllib.request, uuid, webbrowser

BASE = os.environ.get("TOKA_URL", "https://toka.magicagents.online")
HOME = os.path.expanduser("~/.config/toka")
TOKEN = os.environ.get("TOKA_TOKEN_FILE", os.path.join(HOME, "token.json"))
PREFIX = "EF"
HERE = os.path.dirname(os.path.realpath(__file__))
MAPS = [os.environ.get("TOKA_MAP", ""), os.path.join(HERE, "..", "..", "docs", "agents", "toka_map.json"),
        os.path.join(HOME, "map.json")]
COLUMNS = ["Backlog", "Needs spec", "Blocked", "Ready", "In progress", "PR open", "Done", "Canceled"]
UA = "toka-cli/1"


# ---------------------------------------------------------------- transport
class Client:
    def __init__(self):
        if not os.path.exists(TOKEN):
            sys.exit("Not signed in. Run: toka login")
        self.tok = json.load(open(TOKEN))
        self.sid, self.n = None, 0
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "toka-cli", "version": "1"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _refresh(self):
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": self.tok["refresh_token"],
                                       "client_id": self.tok["client_id"], "resource": f"{BASE}/mcp"}).encode()
        req = urllib.request.Request(f"{BASE}/oauth/token", body, {"content-type": "application/x-www-form-urlencoded", "user-agent": UA})
        try:
            new = json.loads(urllib.request.urlopen(req, timeout=30).read())
        except urllib.error.HTTPError:
            sys.exit("Toka session expired. Run: toka login")
        new["client_id"] = self.tok["client_id"]
        new.setdefault("refresh_token", self.tok["refresh_token"])
        self.tok = new
        _save_token(new)

    def _post(self, payload, retry=True):
        h = {"content-type": "application/json", "accept": "application/json, text/event-stream", "user-agent": UA,
             "authorization": f"Bearer {self.tok['access_token']}", "mcp-protocol-version": "2025-06-18"}
        if self.sid:
            h["mcp-session-id"] = self.sid
        req = urllib.request.Request(f"{BASE}/mcp", json.dumps(payload).encode(), h)
        for attempt in range(6):
            try:
                with urllib.request.urlopen(req, timeout=40) as r:
                    self.sid = r.headers.get("mcp-session-id") or self.sid
                    raw = r.read().decode()
                    break
            except urllib.error.HTTPError as e:
                if e.code == 401 and retry:
                    self._refresh()
                    return self._post(payload, retry=False)
                if e.code in (429, 502, 503, 504) and attempt < 5:
                    time.sleep(2 ** attempt)
                    continue
                sys.exit(f"Toka HTTP {e.code}: {e.read().decode()[:300]}")
            except (TimeoutError, ConnectionError, urllib.error.URLError, OSError):
                if attempt < 5:
                    time.sleep(1 + attempt)
                    continue
                raise
        if not raw.strip():
            return None
        if raw.lstrip().startswith("{"):
            return json.loads(raw)
        msgs = [json.loads(l[5:]) for l in raw.splitlines() if l.startswith("data:") and l[5:].strip()]
        return msgs[-1] if msgs else None

    def _rpc(self, method, params):
        self.n += 1
        r = self._post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        if r and "error" in r:
            sys.exit(f"Toka error: {r['error']}")
        return r["result"]

    def call(self, name, args):
        res = self._rpc("tools/call", {"name": name, "arguments": args})
        out = res.get("structuredContent")
        if out is None:
            text = "".join(c.get("text", "") for c in res.get("content", []))
            try:
                out = json.loads(text)
            except ValueError:
                out = text
        if res.get("isError"):
            sys.exit(f"Toka rejected {name}: {out}")
        return out


def _save_token(tok):
    os.makedirs(HOME, exist_ok=True)
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tok, f)


# ---------------------------------------------------------------- login
def login():
    port = 8765
    redirect = f"http://127.0.0.1:{port}/callback"

    def post(url, data, js=False):
        body = json.dumps(data).encode() if js else urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(url, body, {"content-type": "application/json" if js else "application/x-www-form-urlencoded", "user-agent": UA})
        return json.loads(urllib.request.urlopen(req, timeout=30).read())

    cid = post(f"{BASE}/oauth/register", {"client_name": "toka-cli", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
                                          "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": "read write claim media"}, js=True)["client_id"]
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = f"{BASE}/oauth/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": cid, "redirect_uri": redirect, "scope": "read write claim media", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": f"{BASE}/mcp"})
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
            ok = q.get("state") == state and "code" in q
            if q.get("state") == state:
                got.update(q)
            self.send_response(200 if ok else 400)
            self.send_header("content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Signed in to Toka. You can close this tab." if ok else b"Sign-in failed.")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    srv.timeout = 600
    print("Opening your browser to sign in to Toka...")
    webbrowser.open(url)
    while "code" not in got and "error" not in got:
        srv.handle_request()
    if "code" not in got:
        sys.exit(f"Sign-in failed: {got}")
    tok = post(f"{BASE}/oauth/token", {"grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect,
                                       "client_id": cid, "code_verifier": verifier, "resource": f"{BASE}/mcp"})
    tok["client_id"] = cid
    _save_token(tok)
    print("Signed in. Token saved to", TOKEN)


# ---------------------------------------------------------------- helpers
def load_map():
    for p in MAPS:
        if p and os.path.exists(p):
            return json.load(open(p))
    return {}


def to_ident(ref, mp):
    ref = ref.strip()
    m = re.fullmatch(r"(?i)(be|fe|lp)\s?#?(\d+)", ref)
    if m:
        key = f"{m.group(1).upper()}#{m.group(2)}"
        if key not in mp:
            sys.exit(f"{key} is not in the GitHub-to-Toka map (it was created after the import? use its EF number)")
        return mp[key]
    m = re.fullmatch(rf"(?i){PREFIX}-?(\d+)", ref)
    if m:
        return f"{PREFIX}-{int(m.group(1))}"
    sys.exit(f"Cannot read ticket reference: {ref!r} (use EF-123 or BE#123)")


class Board:
    def __init__(self):
        self.c = Client()
        self.mp = load_map()
        p = next((p for p in self.c.call("list_projects", {"limit": 100})["items"] if p["name"] == "EximFlow"), None)
        if not p:
            sys.exit("EximFlow project not found in Toka")
        self.project = p["id"]
        self.team = next(t["id"] for t in self.c.call("list_teams", {"limit": 100})["items"]
                         if t["prefix"] == PREFIX and not t.get("archived_at") and not t.get("deleted_at"))
        wf = self.c.call("get_project_workflow", {"project_id": self.project})
        cols = wf.get("columns", wf) if isinstance(wf, dict) else wf
        self.col = {c["name"]: c for c in cols}
        self.col_by_id = {c["id"]: c["name"] for c in cols}

    def issue(self, ref):
        ident = to_ident(ref, self.mp)
        items = self.c.call("search_issues", {"q": ident, "project_id": self.project, "limit": 20})["items"]
        hit = next((i for i in items if i["identifier"] == ident), None)
        if not hit:
            sys.exit(f"{ident} not found in Toka")
        return self.c.call("get_issue", {"issue_id": hit["id"]})

    def key(self):
        return str(uuid.uuid4())


def md_to_doc(md):
    """Markdown subset -> Toka document: headings, bullets, numbers, checklists, code fences, paragraphs."""
    def nid():
        return str(uuid.uuid4())

    def para(t):
        return {"type": "paragraph", "attrs": {"id": nid()}, **({"content": [{"type": "text", "text": t}]} if t else {})}

    out, lines, i = [], md.replace("\r\n", "\n").split("\n"), 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("```"):
            lang, body = ln[3:].strip().split(" ")[0] or None, []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                body.append(lines[i]); i += 1
            i += 1
            out.append({"type": "codeBlock", "attrs": {"id": nid(), "language": lang},
                        **({"content": [{"type": "text", "text": "\n".join(body)}]} if "\n".join(body) else {})})
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            out.append({"type": "heading", "attrs": {"id": nid(), "level": len(m.group(1))}, "content": [{"type": "text", "text": m.group(2)}]})
            i += 1
            continue
        if re.match(r"^\s*[-*]\s+\[[ xX]\]\s", ln):
            items = []
            while i < len(lines) and (mm := re.match(r"^\s*[-*]\s+\[([ xX])\]\s+(.*)$", lines[i])):
                items.append({"type": "taskItem", "attrs": {"id": nid(), "checked": mm.group(1) != " "}, "content": [para(mm.group(2))]})
                i += 1
            out.append({"type": "taskList", "attrs": {"id": nid()}, "content": items})
            continue
        if re.match(r"^\s*[-*]\s+", ln):
            items = []
            while i < len(lines) and (mm := re.match(r"^\s*[-*]\s+(.*)$", lines[i])):
                items.append({"type": "listItem", "attrs": {"id": nid()}, "content": [para(mm.group(1))]})
                i += 1
            out.append({"type": "bulletList", "attrs": {"id": nid()}, "content": items})
            continue
        if re.match(r"^\s*\d+[.)]\s+", ln):
            items = []
            while i < len(lines) and (mm := re.match(r"^\s*\d+[.)]\s+(.*)$", lines[i])):
                items.append({"type": "listItem", "attrs": {"id": nid()}, "content": [para(mm.group(1))]})
                i += 1
            out.append({"type": "orderedList", "attrs": {"id": nid(), "start": 1, "type": None}, "content": items})
            continue
        if ln.strip():
            buf = [ln.strip()]
            i += 1
            while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,6}\s|```|\s*[-*]\s|\s*\d+[.)]\s)", lines[i]):
                buf.append(lines[i].strip()); i += 1
            out.append(para(" ".join(buf)))
            continue
        i += 1
    return {"type": "doc", "content": out or [para("")]}


# ---------------------------------------------------------------- commands
def show(b, a):
    i = b.issue(a.ref)
    col = b.col_by_id.get(i["column_id"], i["status"])
    print(f"{i['identifier']}  {i['title']}")
    print(f"column: {col}  status: {i['status']}  type: {i['type']}  priority: {i['priority']}  revision: {i['revision']}")
    print("labels:", ", ".join(i["labels"]) or "-")
    if i["parent_id"]:
        par = b.c.call("get_issue", {"issue_id": i["parent_id"]})
        print("parent:", par["identifier"], par["title"])
    print("\n" + i["markdown"].strip())
    if a.comments:
        cur = None
        while True:
            r = b.c.call("list_comments", {"issue_id": i["id"], "limit": 100, **({"cursor": cur} if cur else {})})
            for c in r["items"]:
                print(f"\n--- comment {c['created_at'][:16]} ---\n{c['body']}")
            cur = r.get("next_cursor")
            if not cur:
                break


def comment(b, a):
    text = sys.stdin.read() if a.text == "-" else a.text
    i = b.issue(a.ref)
    for n in range(0, len(text), 19000):
        b.c.call("add_comment", {"issue_id": i["id"], "body": text[n:n + 19000], "idempotency_key": b.key()})
    print(f"commented on {i['identifier']}")


def move(b, a):
    names = {n.lower(): n for n in COLUMNS}
    if a.column.lower() not in names:
        sys.exit("Column must be one of: " + " | ".join(COLUMNS))
    col = b.col[names[a.column.lower()]]
    i = b.issue(a.ref)
    r = b.c.call("update_issue", {"issue_id": i["id"], "revision": i["revision"], "status": col["status"], "column_id": col["id"],
                                  "idempotency_key": b.key()})
    print(f"{i['identifier']} -> {col['name']}")


def label(b, a):
    i = b.issue(a.ref)
    cur = list(i["labels"])
    for x in filter(None, (a.remove or "").split(",")):
        cur = [l for l in cur if l != x.strip()]
    for x in filter(None, (a.add or "").split(",")):
        if x.strip() not in cur:
            cur.append(x.strip())
    b.c.call("update_issue", {"issue_id": i["id"], "revision": i["revision"], "labels": cur, "idempotency_key": b.key()})
    print(f"{i['identifier']} labels: {', '.join(cur)}")


def ready(b, a):
    col = b.col["Ready"]
    rows, cur = [], None
    while True:
        r = b.c.call("list_issues", {"project_id": b.project, "column_id": col["id"], "limit": 100, **({"cursor": cur} if cur else {})})
        rows += r["items"]
        cur = r.get("next_cursor")
        if not cur:
            break
    rows = [x for x in rows if x["type"] != "Epic" and "type:epic" not in x["labels"]]
    rows.sort(key=lambda x: (x["priority"] or 9, x["created_at"]))
    for x in rows[: a.limit]:
        model = next((l for l in x["labels"] if l.startswith("model:")), "")
        print(f"{x['identifier']:8} p{x['priority']} {model:13} {x['title'][:90]}")
    print(f"({len(rows)} ready)")


def find(b, a):
    r = b.c.call("search_issues", {"q": a.text, "project_id": b.project, "limit": 30})
    for x in r["items"]:
        print(f"{x['identifier']:8} {b.col_by_id.get(x['column_id'], x['status']):12} {x['title'][:90]}")


def new(b, a):
    body = sys.stdin.read() if a.body_file == "-" else (open(a.body_file).read() if a.body_file else "")
    col = b.col[next(n for n in COLUMNS if n.lower() == (a.column or "Backlog").lower())]
    args = {"team_id": b.team, "project_id": b.project, "title": a.title, "document": md_to_doc(body), "type": a.type,
            "status": col["status"], "column_id": col["id"], "labels": [x.strip() for x in (a.labels or "").split(",") if x.strip()],
            "idempotency_key": b.key()}
    if a.parent:
        args["parent_id"] = b.issue(a.parent)["id"]
    r = b.c.call("create_issue", args)
    print(r["identifier"], a.title)


def main():
    p = argparse.ArgumentParser(prog="toka", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("login")
    v = s.add_parser("view"); v.add_argument("ref"); v.add_argument("--comments", action="store_true")
    c = s.add_parser("comment"); c.add_argument("ref"); c.add_argument("text")
    m = s.add_parser("move"); m.add_argument("ref"); m.add_argument("column")
    l = s.add_parser("label"); l.add_argument("ref"); l.add_argument("--add"); l.add_argument("--remove")
    r = s.add_parser("ready"); r.add_argument("--limit", type=int, default=30)
    f = s.add_parser("find"); f.add_argument("text")
    n = s.add_parser("new"); n.add_argument("--title", required=True); n.add_argument("--body-file"); n.add_argument("--column")
    n.add_argument("--labels"); n.add_argument("--type", default="Task"); n.add_argument("--parent")
    a = p.parse_args()
    if a.cmd == "login":
        return login()
    b = Board()
    {"view": show, "comment": comment, "move": move, "label": label, "ready": ready, "find": find, "new": new}[a.cmd](b, a)


if __name__ == "__main__":
    main()
