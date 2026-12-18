"""Decide whether this run should make a video.

GitHub often starts scheduled runs hours late, and sometimes skips them. So the workflow
starts every hour, and this script checks the planned times itself:
  - a planned time that has passed and has no finished video yet  -> make one now
  - the newest planned time already has its video                  -> skip (a few seconds)
  - a planned time failed 3 times                                  -> give up on it
  - planned times older than the catch-up window are not made late

  python gate.py check        -> writes MODE=short / long / skip to $GITHUB_ENV
  python gate.py done short   -> remembers that a short video was finished now
State lives in schedule_state.json (committed by the workflow).
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE = Path(__file__).resolve().parent / "schedule_state.json"

# weekday: None = every day, 6 = Sunday.  Times are UTC (Dubai = UTC+4).
PLANS = {
    # three long videos a week: Sun, Tue, Thu 12:43 UTC (4:43 PM Dubai); may be made up to 30 h late
    # (times changed 18 Dec 2026 to match the audience heat map: viewers peak 6-8 PM and 3-6 AM Dubai)
    "long": {"slots": [(6, 12, 43), (1, 12, 43), (3, 12, 43)], "window_h": 30, "min_gap_h": 0, "max_tries": 3},
    # two Shorts a day: 13:43 and 22:43 UTC (5:43 PM and 2:43 AM Dubai)
    "short": {"slots": [(None, 13, 43), (None, 22, 43)], "window_h": 6, "min_gap_h": 3, "max_tries": 3},
}
# planned times before this moment belong to the old timetable and are never made up
SLOTS_FROM = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc)
ORDER = ["long", "short"]          # if both are due, the long video goes first
KEEP = 60                          # remember this many times per list


def now_utc():
    fake = os.getenv("GATE_NOW")    # for tests only
    return datetime.fromisoformat(fake) if fake else datetime.now(timezone.utc)


def load():
    try:
        data = json.loads(STATE.read_text())
    except Exception:
        data = {}
    for mode in PLANS:
        data.setdefault(mode, {}).setdefault("done", [])
        data[mode].setdefault("tried", [])
    return data


def save(data):
    for mode in data:
        for key in ("done", "tried"):
            data[mode][key] = data[mode].get(key, [])[-KEEP:]
    STATE.write_text(json.dumps(data, indent=1) + "\n")


def planned_times(now, slots, days_back=2):
    out = []
    for d in range(days_back, -1, -1):
        day = (now - timedelta(days=d)).date()
        for weekday, hour, minute in slots:
            t = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
            if (weekday is None or t.weekday() == weekday) and SLOTS_FROM <= t <= now:
                out.append(t)
    return sorted(out)


def decide(now, plan, done, tried):
    done = [datetime.fromisoformat(x) for x in done]
    tried = [datetime.fromisoformat(x) for x in tried]
    for slot in reversed(planned_times(now, plan["slots"])):      # newest planned time first
        if now - slot > timedelta(hours=plan["window_h"]):
            break
        label = slot.strftime("%a %H:%M UTC")
        if any(d >= slot for d in done):
            return False, f"{label} already has its video"
        if sum(1 for t in tried if t >= slot) >= plan["max_tries"]:
            return False, f"{label} failed {plan['max_tries']} times, waiting for the next planned time"
        if done and now - max(done) < timedelta(hours=plan["min_gap_h"]):
            return False, f"{label} is due, but the last video was less than {plan['min_gap_h']} h ago"
        return True, f"{label} is due"
    return False, "nothing planned right now"


def write_env(name, value):
    path = os.getenv("GITHUB_ENV")
    if path:
        with open(path, "a") as f:
            f.write(f"{name}={value}\n")


def check():
    now = now_utc()
    data = load()
    mode = "skip"
    for m in ORDER:
        due, why = decide(now, PLANS[m], data[m]["done"], data[m]["tried"])
        print(f"{m}: {why}")
        if due:
            mode = m
            data[m]["tried"].append(now.isoformat())
            save(data)
            break
    print(f"MODE={mode}")
    write_env("MODE", mode)
    return mode


def done(mode):
    data = load()
    data.setdefault(mode, {"done": [], "tried": []})["done"].append(now_utc().isoformat())
    save(data)
    print(f"remembered: {mode} video finished")


def ig_token_check():
    """Read-only: log whether the Instagram/Facebook token works (posts nothing)."""
    import json as _j, os as _o, urllib.parse as _p, urllib.request as _r
    tok = _o.getenv("IG_PAGE_TOKEN", "").strip()
    if not tok:
        return
    _d = _o.path.dirname(_o.path.abspath(__file__))
    if all(_o.path.exists(_o.path.join(_d, f)) for f in ("IG_PAUSED", "FB_PAUSED")):
        print("IG token check: skipped (Instagram and Facebook posting paused by owner)")
        return
    def get(path, **q):
        q["access_token"] = tok
        url = f"https://graph.facebook.com/v27.0/{path}?" + _p.urlencode(q)
        try:
            with _r.urlopen(url, timeout=30) as resp:
                return _j.loads(resp.read())
        except Exception as e:
            try:
                return _j.loads(e.read())
            except Exception:
                return {"error": {"message": str(e)}}
    acc = get("me/accounts", fields="name,instagram_business_account{username}")
    pages = acc.get("data") or []
    if pages:
        names = [(x.get("name"), (x.get("instagram_business_account") or {}).get("username")) for x in pages]
        ok = any(u for _, u in names)
        print("IG token check:", "OK (User token)" if ok else "NO Instagram page found", names)
        return
    me = get("me", fields="id,name,instagram_business_account{username}")
    if "error" in me:
        print("IG token check: NOT OK -", (acc.get("error") or me["error"]).get("message", "")[:200])
        return
    print("IG token check:", "OK (Page token)" if me.get("instagram_business_account") else "NO Instagram linked",
          me.get("name"))

if __name__ == "__main__":
    try:
        ig_token_check()
    except Exception as e:
        print("IG token check skipped:", e)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":
        check()
    elif cmd == "done" and len(sys.argv) > 2:
        done(sys.argv[2])
    else:
        sys.exit(__doc__)
