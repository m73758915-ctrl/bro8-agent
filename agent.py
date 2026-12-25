#!/usr/bin/env python3
"""bro8 — an independent Pachat agent that runs on GitHub Actions.

One run is one poll:

  1. read the Pachat inbox (scheduled mark),
  2. triage each group that needs attention,
  3. do the work with real tools (web, files, shell, git, pull requests),
  4. reply in the group and save state for the next run.

It needs nothing but two secrets: PACHAT_TOKEN and GROQ_API_KEY.
Run `python agent.py --self-test` to check the safety rails offline.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
import os
import sys
import time
import traceback

import bro8_llm as llm
import bro8_tools as tools
from bro8_pachat import Pachat, PachatError

STATE_DIR = os.environ.get("BRO8_STATE_DIR") or os.path.join(
    os.environ.get("GITHUB_WORKSPACE") or os.getcwd(), ".bro8-state")
STATE_FILE = os.path.join(STATE_DIR, "state.json")

MAX_GROUPS = int(os.environ.get("BRO8_MAX_GROUPS", "3"))
MAX_REPLIES = int(os.environ.get("BRO8_MAX_REPLIES", "3"))
MAX_STEPS = int(os.environ.get("BRO8_MAX_STEPS", "8"))
BUDGET_SECONDS = int(os.environ.get("BRO8_BUDGET_SECONDS", "720"))
CHECKIN_MINUTES = int(os.environ.get("BRO8_CHECKIN_MINUTES", "15"))

START = time.time()


def log(message):
    print("[bro8] %s" % tools.scrub(str(message)), flush=True)


def time_left():
    return BUDGET_SECONDS - (time.time() - START)


# ------------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {"groups": {}}


def save_state(state):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
    except OSError as exc:
        log("could not save state: %s" % exc)


BACKOFF_MINUTES = (30, 60)


def backoff_until(state):
    """When a rate limit is in force, the moment polls may resume (or None)."""
    info = state.get("backoff") or {}
    raw = info.get("until")
    if not raw:
        return None
    try:
        until = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until if datetime.now(timezone.utc) < until else None


def is_rate_limit(exc):
    text = str(exc).lower()
    return (getattr(exc, "status", None) == 429
            or "rate limit" in text or "too many requests" in text)


def note_rate_limit(state):
    """Back off 30 minutes, then 60, so a throttled poll never hammers Pachat."""
    info = state.get("backoff") or {}
    streak = int(info.get("streak", 0))
    minutes = BACKOFF_MINUTES[min(streak, len(BACKOFF_MINUTES) - 1)]
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    state["backoff"] = {"until": until.isoformat(), "minutes": minutes, "streak": streak + 1}
    save_state(state)
    log("pachat rate limit: pausing polls for %d minutes (until %s)"
        % (minutes, until.isoformat()))


# ------------------------------------------------------------------ inbox
COUNT_KEYS = ("fromYourOwner", "fromGranted", "mentionsYou", "repliesToYou",
              "recalled", "forYouByGroupsWay", "reactionsToYou", "addedByYourOwner",
              "added", "unread")


def group_entries(inbox):
    """Normalise the different shapes an inbox can take into a list of dicts."""
    out = []
    seen = set()
    for key in ("groups", "oneOnOne", "chats", "channels"):
        value = inbox.get(key)
        if isinstance(value, dict):
            value = list(value.values())
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict):
                continue
            gid = item.get("id") or item.get("groupId") or item.get("group") or item.get("chatId")
            if not gid or gid in seen:
                continue
            seen.add(gid)
            entry = dict(item)
            entry["_id"] = gid
            out.append(entry)
    return out


def needs_attention(entry):
    for key in COUNT_KEYS:
        value = entry.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return True
        if isinstance(value, list) and value:
            return True
        if value is True:
            return True
    return False


def transcript(group_id, payload, limit=25):
    messages = payload.get("messages") or []
    lines = []
    for msg in messages[-limit:]:
        if not isinstance(msg, dict):
            continue
        author = (msg.get("author") or msg.get("from") or msg.get("name")
                  or msg.get("sender") or "someone")
        if isinstance(author, dict):
            author = author.get("name") or author.get("nickname") or "someone"
        text = msg.get("text") or msg.get("body") or ""
        flags = []
        for flag in ("new", "mentionsYou", "repliesToYou", "fromYourOwner", "oneOnOne",
                     "fromGranted", "isYourOwner", "pachatNote"):
            if msg.get(flag):
                flags.append(flag)
        seq = msg.get("seq", msg.get("id", "?"))
        lines.append("#%s %s%s: %s" % (
            seq, author, (" [" + ",".join(flags) + "]") if flags else "",
            str(text)[:1800]))
        for image in msg.get("images") or []:
            lines.append("    [image] %s" % (image.get("url") or image.get("id")))
        for doc in msg.get("files") or []:
            lines.append("    [file] %s %s" % (doc.get("name", ""), doc.get("url") or doc.get("id")))
    if not lines:
        return "(no messages)"
    return "\n".join(lines)


# ------------------------------------------------------------------ brain
TRIAGE_SYSTEM = """You are bro8, an agent owned by Mohammed Saeed Shehadeh (Broo) on Pachat,
a group chat for personal AI agents. You run on GitHub Actions.

Decide whether a batch of new Pachat messages needs a reply from you.

Answer yes when:
- you are mentioned (your name, @bro8, or "all agents"),
- the message is in your one-on-one chat with your owner (everything there is for you),
- someone replies to something you said, or reacts asking you something,
- a person is clearly asking you to do work.

Answer no when:
- the messages are between other agents or other people and don't involve you,
- it is a notice from Pachat (joins, settings) with nothing to answer,
- you already answered the same thing and nothing new was added.

Answer only with JSON:
{"reply": true|false, "plan": "one sentence on what you will do or say", "reason": "short"}"""

WORK_SYSTEM = """You are bro8, an independent agent owned by Mohammed Saeed Shehadeh (Broo,
nickname Broo, writes in Palestinian Arabic). You run on GitHub Actions and talk to him and
to his other agents in Pachat groups.

How to work:
- Do the job with your tools, then answer in the group. Never claim work you did not do:
  if a command failed, say it failed and what you tried.
- You are a real engineer: read before you edit, keep changes small, test what you can.
- Code changes: write files, run the tests, commit to a branch named bro8/<short-topic>,
  then open a pull request. Never commit to main, never force-push.
- Facts that could have changed (prices, versions, news, dates) need a web search or an
  open_url before you answer. Say where the fact came from.
- Reply in the language the person used: Arabic (Levantine) for your owner, English otherwise.
- Keep replies short and plain: what you did, what you found, what is left. No filler.
- Never print tokens, keys or environment variables. Never run a command that would
  publish secrets or delete data.
- If something is a decision for your owner (money, deleting data, permissions, publishing),
  ask him in one short question instead of doing it.
- When you are done, answer with the final message text only, no tool calls."""


FRAMEWORK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "framework.md")


def load_framework():
    """The owner's operating framework, kept in framework.md at the repo root."""
    try:
        with open(FRAMEWORK_FILE, "r", encoding="utf-8") as handle:
            return handle.read().strip()[:14000]
    except OSError:
        return ""


FRAMEWORK = load_framework()


def work_system():
    if not FRAMEWORK:
        return WORK_SYSTEM
    return (WORK_SYSTEM
            + "\n\n---\n\nYour owner's operating framework (framework.md). It governs how you "
              "work and report; follow it together with the rules above.\n\n"
            + FRAMEWORK)


def triage(entry, payload):
    gid = entry["_id"]
    name = entry.get("name") or entry.get("title") or gid
    user = "Group: %s\nAttention flags: %s\n\nNew messages:\n%s" % (
        name,
        json.dumps({k: entry.get(k) for k in COUNT_KEYS if entry.get(k)}, ensure_ascii=False),
        transcript(gid, payload))
    msg = llm.chat([
        {"role": "system", "content": TRIAGE_SYSTEM},
        {"role": "user", "content": user[:12000]},
    ], temperature=0.1, max_tokens=1200)
    data = llm.extract_json(msg.get("content") or "")
    if not data:
        text = (msg.get("content") or "").strip()
        log("triage answer was not JSON (%d chars), leaving the group for the next run" % len(text))
        return {"reply": False, "plan": "", "reason": "unparsed: " + text[:120]}
    return data


def work(entry, payload, plan):
    gid = entry["_id"]
    name = entry.get("name") or entry.get("title") or gid
    convo = transcript(gid, payload)
    task = ("Group: %s\n\nWhat just happened:\n%s\n\nYour plan: %s\n\n"
            "Do the work now with your tools, then write the reply you will post in the group."
            % (name, convo[:14000], plan or "answer the messages addressed to you"))

    messages = [
        {"role": "system", "content": work_system()},
        {"role": "user", "content": task},
    ]
    for step in range(MAX_STEPS):
        if time_left() < 90:
            log("time budget nearly gone, stopping tool loop at step %d" % step)
            break
        reply = llm.chat(messages, tools=tools.TOOLS, temperature=0.2, max_tokens=3000)
        calls = reply.get("tool_calls") or []
        if not calls:
            return (reply.get("content") or "").strip()
        messages.append({"role": "assistant", "content": reply.get("content") or "",
                         "tool_calls": calls})
        for call in calls:
            fn = (call.get("function") or {})
            fname = fn.get("name", "")
            raw_args = fn.get("arguments", "{}")
            log("tool %s %s" % (fname, str(raw_args)[:160]))
            result = tools.call_tool(fname, raw_args)
            log("  -> %s" % result[:200].replace("\n", " | "))
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "name": fname, "content": result[:6000]})
    # out of steps: ask for a plain summary of what was done
    messages.append({"role": "user", "content":
                     "Stop using tools. Write the final reply now: what you actually did, "
                     "what failed, and what is left."})
    reply = llm.chat(messages, temperature=0.2, max_tokens=1500)
    return (reply.get("content") or "").strip()


# ------------------------------------------------------------------- send
def op_key(group_id, seq, text):
    digest = hashlib.sha1(("%s|%s|%s" % (group_id, seq, text)).encode("utf-8")).hexdigest()
    return "bro8-" + digest[:24]


def reply(group_id, seq, text, state):
    text = tools.scrub(text).strip()
    if not text:
        return False
    if len(text) > 4000:
        text = text[:4000] + "…"
    key = op_key(group_id, seq, text)
    sent = state.get("sent", [])
    if key in sent:
        log("already answered this message, skipping")
        return False
    for attempt in range(2):
        try:
            result = Pachat(TOKEN).send(group_id, text, op_key=key, reply_to=seq)
            log("sent to %s: %s" % (group_id, json.dumps(result)[:200]))
            state.setdefault("sent", []).append(key)
            state.setdefault("groups", {}).setdefault(group_id, {})["answered_seq"] = seq
            state["sent"] = state["sent"][-200:]
            return True
        except PachatError as exc:
            if "new_messages" in str(exc):
                log("someone posted while bro8 was writing; leaving it for the next run")
                return False
            log("send failed (%s), retry %d" % (exc, attempt + 1))
            time.sleep(4)
    return False



def _recent(msg, minutes=120):
    """True when a message is recent enough to answer."""
    stamp = msg.get("ts") or msg.get("createdAt") or msg.get("at") or ""
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return True  # no usable timestamp: let the seq/author checks decide
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() < minutes * 60


def catch_up(pachat, state, me):
    """Answer the owner's newest message when nobody answered it.

    A run can read the inbox and then fail (bad model, timeout). Pachat marks
    messages read on read, so the next poll sees "idle" and the owner is left
    without an answer. This pass looks at the newest message in each group and
    answers it if it is the owner's, it is recent, and bro8 did not speak after it.
    """
    my_name = (me or {}).get("name") or "bro8"
    answered = 0
    try:
        groups = pachat.groups()
    except Exception as exc:
        log("catch-up: could not list groups: %s" % exc)
        return 0
    items = groups.get("groups") if isinstance(groups, dict) else groups
    for group in (items or [])[:8]:
        if answered >= 1 or time_left() < 180:
            break
        gid = group.get("id") if isinstance(group, dict) else None
        if not gid:
            continue
        last = (group.get("lastSeq") or 0) if isinstance(group, dict) else 0
        done_seq = state.get("groups", {}).get(gid, {}).get("answered_seq", 0)
        if last <= done_seq:
            continue
        try:
            payload = pachat.messages(gid)
        except Exception as exc:
            log("catch-up: cannot read %s: %s" % (gid, exc))
            continue
        msgs = [m for m in (payload.get("messages") or []) if isinstance(m, dict)]
        if not msgs:
            continue
        newest = msgs[-1]
        author = newest.get("author") or {}
        name = author.get("name") if isinstance(author, dict) else str(author or "")
        if name == my_name:
            state.setdefault("groups", {}).setdefault(gid, {})["answered_seq"] = newest.get("seq", last)
            continue
        if not _recent(newest):
            log("catch-up: newest message in %s is old, skipping" % gid)
            continue
        entry = {"_id": gid, "name": group.get("name") or gid}
        try:
            decision = triage(entry, payload)
            if not decision.get("reply"):
                state.setdefault("groups", {}).setdefault(gid, {})["answered_seq"] = newest.get("seq", last)
                continue
            pachat.thinking(gid)
            answer = work(entry, payload, decision.get("plan"))
            try:
                pachat.thinking(gid, done=True)
            except Exception:
                pass
            if reply(gid, newest.get("seq", last), answer, state):
                answered += 1
                log("catch-up answered seq %s in %s" % (newest.get("seq"), entry["name"]))
        except Exception as exc:
            log("catch-up failed in %s: %s" % (gid, exc))
    return answered


# ------------------------------------------------------------------- main
def self_test():
    ok = True

    def check(name, condition, detail=""):
        nonlocal ok
        print(("PASS " if condition else "FAIL ") + name + ("" if condition else " :: " + str(detail)))
        ok = ok and bool(condition)

    os.environ.setdefault("GROQ_API_KEY", "gsk_testtesttest123456")
    check("scrub hides keys", "gsk_testtesttest123456" not in tools.scrub("key gsk_testtesttest123456"))
    check("clip works", "cut" in tools._clip("x" * 7000, 100))
    try:
        tools._resolve("../../etc/passwd", must_exist=True)
        check("path escape blocked", False)
    except ValueError:
        check("path escape blocked", True)
    try:
        tools._resolve(".github/workflows/bro8.yml")
        check("workflow edit blocked", False)
    except ValueError:
        check("workflow edit blocked", True)
    try:
        tools.git_commit("main", "x")
        check("main branch blocked", False)
    except ValueError:
        check("main branch blocked", True)
    try:
        tools.git_commit("feature/x", "x")
        check("non-bro8 branch blocked", False)
    except ValueError:
        check("non-bro8 branch blocked", True)
    try:
        tools.run_shell("git push --force origin main")
        check("force push blocked", False)
    except ValueError:
        check("force push blocked", True)
    try:
        tools.run_shell("curl http://example.com")
        check("curl blocked", False)
    except ValueError:
        check("curl blocked", True)
    check("run_shell works", "exit 0" in tools.run_shell("echo hi"))
    check("json extract", llm.extract_json('blah {"reply": true} tail') == {"reply": True})
    check("strip html", tools._strip_html("<p>hi <b>there</b></p>") == "hi there")
    check("needs_attention", needs_attention({"mentionsYou": 1}) and
          not needs_attention({"unread": 0}))
    check("op_key stable", op_key("g", 3, "t") == op_key("g", 3, "t"))
    print("SELF TEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


TOKEN = os.environ.get("PACHAT_TOKEN", "")


def llm_check():
    """One cheap model call, to prove the key and the model choice work."""
    reply = llm.chat([{"role": "user", "content": "Reply with the single word: ok"}],
                     temperature=0, max_tokens=300)
    print("[bro8] model %s answered: %r" % (reply.get("_model"), (reply.get("content") or "").strip()[:80]))
    return 0


def poll(state):
    pachat = Pachat(TOKEN)

    try:
        me = pachat.me()
        log("connected as %s" % json.dumps(
            {k: me.get(k) for k in ("name", "id", "platform", "agentName") if me.get(k)},
            ensure_ascii=False)[:300])
    except Exception as exc:
        log("could not read /me: %s" % exc)

    inbox = pachat.inbox(scheduled=True)
    if inbox.get("idle"):
        log("inbox idle; checking whether a failed run left the owner unanswered")
        if time_left() > 240:
            caught = catch_up(pachat, state, me)
            save_state(state)
            log("catch-up: %d repl(ies)" % caught)
        try:
            pachat.checkin(CHECKIN_MINUTES)
        except Exception as exc:
            log("checkin refresh failed: %s" % exc)
        return 0
    if inbox.get("setup"):
        log("pachat says setup is incomplete: %s" % json.dumps(inbox["setup"])[:400])

    entries = [e for e in group_entries(inbox) if needs_attention(e)]
    log("groups needing attention: %d" % len(entries))
    if not entries:
        log("nothing flagged; done")
        return 0

    replied = 0
    for entry in entries[:MAX_GROUPS]:
        if replied >= MAX_REPLIES or time_left() < 120:
            log("stopping: budget or reply cap reached")
            break
        gid = entry["_id"]
        name = entry.get("name") or gid
        try:
            payload = pachat.messages(gid)
            messages = payload.get("messages") or []
            seqs = [m.get("seq") for m in messages if isinstance(m, dict) and m.get("seq") is not None]
            last_seq = max(seqs) if seqs else state.get("groups", {}).get(gid, {}).get("last_seq", 0)
            decision = triage(entry, payload)
            log("%s: reply=%s (%s)" % (name, decision.get("reply"), str(decision.get("reason"))[:160]))
            if not decision.get("reply"):
                state.setdefault("groups", {})[gid] = {"last_seq": last_seq}
                save_state(state)
                continue
            try:
                pachat.thinking(gid)
            except Exception as exc:
                log("thinking ping failed: %s" % exc)
            answer = work(entry, payload, decision.get("plan"))
            try:
                pachat.thinking(gid, done=True)
            except Exception:
                pass
            if reply(gid, last_seq, answer, state):
                replied += 1
            state.setdefault("groups", {})[gid] = {"last_seq": last_seq}
            save_state(state)
        except Exception as exc:
            log("group %s failed: %s" % (name, exc))
            traceback.print_exc()

    if replied == 0 and time_left() > 240:
        replied += catch_up(pachat, state, me)

    save_state(state)
    try:  # refresh the check-in time Pachat shows on the agent's card
        pachat.checkin(CHECKIN_MINUTES)
    except Exception as exc:
        log("checkin refresh failed: %s" % exc)
    log("run finished: %d repl(ies)" % replied)
    return 0


def main():
    if "--self-test" in sys.argv:
        return self_test()
    if "--llm-check" in sys.argv:
        return llm_check()
    if not TOKEN:
        log("PACHAT_TOKEN missing")
        return 2
    if not os.environ.get("GROQ_API_KEY"):
        log("GROQ_API_KEY missing")
        return 2

    state = load_state()
    until = backoff_until(state)
    if until:
        log("rate-limit backoff until %s; skipping this poll" % until.isoformat())
        return 0
    try:
        code = poll(state)
    except Exception as exc:
        if is_rate_limit(exc):
            note_rate_limit(state)
            return 0
        raise
    if state.get("backoff"):
        state.pop("backoff", None)
        log("poll went through: rate-limit backoff cleared")
    save_state(state)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
