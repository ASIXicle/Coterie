"""/hook speaks for an agent only with that agent's token (2026-11-30; adversarial pass A1, 2026-10-26).
Drives the real Handler over loopback on an ephemeral port; only the effects (bird_done, mark_busy,
note_limit, db_log) are recorded instead of run. `python3 test_hook_auth.py`."""
import os, sys, json, hashlib, importlib.util, tempfile, threading, urllib.request, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["COTERIE_AGENTS_JSON"] = os.path.join(HERE, "agents-test.json")
os.environ.setdefault("CHORUSD_STATE_DIR", tempfile.mkdtemp())
os.environ.pop("CHORUSD_HOOK_TOKENS", None); os.environ.pop("CHORUSD_HOOK_AUTH", None)
spec = importlib.util.spec_from_file_location("chorusd", os.path.join(HERE, "..", "chorusd.py"))
c = importlib.util.module_from_spec(spec); spec.loader.exec_module(c)
c.load_birds()
done, busy, logs = [], [], []
c.bird_done = lambda bird, note="", cid=None: done.append(bird)
c.mark_busy = lambda bird, why, cid=None: busy.append(bird)
c.note_limit = lambda bird, limit: None
c.db_log = lambda event, **k: logs.append((event, k))
printed = []
c.print = lambda *a, **k: printed.append(" ".join(str(x) for x in a))   # the module's journal lines
srv = c.ThreadingHTTPServer(("127.0.0.1", 0), c.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_address[1]}/hook"

def post(body, token=None):
    h = {"content-type": "application/json"}
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code

fail = 0
def ok(cond, what):
    global fail
    print(("  PASS " if cond else "  FAIL ") + what)
    fail |= not cond

def sha(t): return hashlib.sha256(t.encode()).hexdigest()
d = tempfile.mkdtemp(); lst = os.path.join(d, "hook-tokens")
def write_list(lines):
    with open(lst + ".new", "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(lst + ".new", lst)

# 1. no list configured: the old behaviour, every post accepted
done.clear()
ok(post({"bird": "bee"}) == 200 and done == ["bee"], "no CHORUSD_HOOK_TOKENS: a Stop with no token is accepted (old behaviour)")

# 2. a list: only the agent's own token speaks for it
c.HOOK_TOKENS_PATH = lst
write_list(["# comment", f"bee {sha('bee-secret')}", f"orch {sha('orch-secret')}", "bee not-a-hash"])
done.clear(); busy.clear(); logs.clear()
ok(post({"bird": "bee"}, "bee-secret") == 200 and done == ["bee"], "bee's own token: Stop accepted")
ok(post({"bird": "bee", "event": "prompt"}, "bee-secret") == 200 and busy == ["bee"], "bee's own token: prompt accepted")
done.clear(); busy.clear()
ok(post({"bird": "bee"}, "orch-secret") == 403 and done == [], "another agent's token: refused, bee's turn not ended")
ok(post({"bird": "bee"}) == 403 and done == [], "no token: refused")
ok(post({"bird": "bee"}, "") == 403, "an empty bearer: refused")
ok(post({"bird": "bee", "event": "prompt"}, "wrong") == 403 and busy == [], "a wrong token on a prompt: refused, not marked busy")
ok(post({"bird": "nobody"}, "bee-secret") == 403, "an agent with no line: refused")
ok(not any(e in ("hook_refused", "hook_unauthenticated") for e, k in logs), "enforce mode: refusals never reach the ledger (F4)")
ok(any(l.startswith("[hook] refused: bee stop") for l in printed), "enforce mode: a refusal is a journal line")
ok(any("? stop" in l for l in printed) and not any("nobody" in l for l in printed), "an unknown name is logged as '?', never echoed")
auth = [k for e, k in logs if e == "hook_authenticated"]
ok(sorted((k["bird"], k["hook_event"]) for k in auth) == [("bee", "prompt"), ("bee", "stop")],
   "one hook_authenticated receipt per agent and event (F2)")
logs.clear(); post({"bird": "bee"}, "bee-secret")
ok(not any(e == "hook_authenticated" for e, k in logs), "and not again for the same agent and event")
printed.clear()
for _ in range(5): post({"bird": "bee"}, "wrong")
ok(sum(1 for l in printed if "token is not this agent's" in l) <= 1, "five refusals of one kind inside a minute: at most one journal line (F4)")

# 3. the list is re-read when it changes: a new token works, the old one stops, no restart
write_list([f"bee {sha('bee-rotated')}"])
done.clear()
ok(post({"bird": "bee"}, "bee-rotated") == 200 and done == ["bee"], "rotated token accepted without a restart")
ok(post({"bird": "bee"}, "bee-secret") == 403, "the old token refused after the rotation")

# 4a. an unreadable list refuses everyone, and repairing its mode is noticed without a restart (F1)
os.chmod(lst, 0)
if os.access(lst, os.R_OK):
    print("  SKIP unreadable-list case (running as root)")
else:
    ok(post({"bird": "bee"}, "bee-rotated") == 403, "list unreadable: refused")
    ok(c.check_hook_auth("bee", "Bearer bee-rotated")[1] == "token list unreadable", "and the reason says so, not 'no token listed'")
    os.chmod(lst, 0o640)
    ok(post({"bird": "bee"}, "bee-rotated") == 200, "after chmod 640 alone (content untouched): accepted, no restart")

# 4. a missing list refuses everyone (fail closed)
os.remove(lst)
done.clear()
ok(post({"bird": "bee"}, "bee-rotated") == 403 and done == [], "list missing: every post refused")

# 5. report mode: checked and logged, accepted
write_list([f"bee {sha('bee-secret')}"])
c.HOOK_AUTH_REPORT = True
c._HOOK_REFUSAL_LAST.clear(); c._HOOK_SEEN.clear()
done.clear(); logs.clear()
ok(post({"bird": "bee"}) == 200 and done == ["bee"], "report mode: a post with no token is accepted")
ok(any(e == "hook_unauthenticated" for e, k in logs), "report mode: and logged as hook_unauthenticated")
logs.clear()
for _ in range(3): post({"bird": "bee"})
ok(not any(e == "hook_unauthenticated" for e, k in logs), "report mode: repeats inside a minute add no ledger line (F4)")
c.HOOK_REFUSAL_EVERY = 0
post({"bird": "bee"})
ok(any(e == "hook_unauthenticated" and k.get("posts") == 4 for e, k in logs), "and the next line carries the count of posts since")
logs.clear()
ok(post({"bird": "bee"}, "bee-secret") == 200 and [e for e, k in logs] == ["hook_authenticated"],
   "report mode: a good token leaves its receipt once")

srv.shutdown()
print("RESULT: all pass" if not fail else "RESULT: FAIL")
sys.exit(1 if fail else 0)
