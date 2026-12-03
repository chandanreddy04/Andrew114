"""
Trip assistant: plan a session by chatting ("First date tonight at a bar
downtown, not sure when I'll be back"). An AI agent decides what to ask
next and calls tools to fill a draft: where you're going and when you'll be
back. It runs on a free model on this computer, through Ollama.

The agent proposes; code checks:
- Every message is first read by the built-in Plan reader (app/plans.py),
  with all its rules: the later time when unsure, AM or PM asked, only
  5 min to 24 h ahead. The agent can't set a time any other way.
- A place is kept only if it's in what you said.
- AM or PM is asked by code, not left to the model.
- The agent can't start a session, send texts or change your Circle: it
  has no tools for that. It ends with the normal Start Session form,
  filled in, and you tap Start.

If Ollama isn't running, is slow or does something odd, a simple built-in
version of the conversation is used instead, so this never blocks you.

The conversation isn't stored: the app sends it with each message.
"""

import json
import logging
import math
import re
import time as clock
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from app import plans
from app.config import get_settings

log = logging.getLogger(__name__)

# Most tool calls the agent may make for one message, so it can't loop.
MAX_STEPS = 5
# Give up on the AI after this long for one message and use the built-in
# version. On a laptop CPU one step takes 5-30 s.
TURN_SECONDS = 80.0
REPLY_MAX = 280
OPTION_MAX = 40
MAX_OPTIONS = 4

# Answers that mean "no place" rather than naming one.
_NO_PLACE = re.compile(
    r"^(?:skip|no|nope|none|nowhere|not sure|idk|i don'?t know|doesn'?t matter|"
    r"just out|out|around)\W*$",
    re.I,
)
# Not a place your Circle could look for ("another place", "a restaurant",
# "somewhere"): a model's made-up answer button, or too vague.
_VAGUE_PLACE = re.compile(
    r"^(?:(?:a|an|another|some|any|other|the other)\s+(?:place|spot|restaurant|bar|friend'?s"
    r"(?:\s+place)?|store|park|house)|somewhere(?:\s+\w+)?|anywhere|elsewhere|other)\W*$",
    re.I,
)
# A question about the place ("Where are you going?", "What's the name of the place?").
_WHERE = re.compile(
    r"\bwhere\b|\b(?:name of|which|what)\b.*\b(?:place|spot|venue|bar|restaurant)\b", re.I
)
# A reply saying the session is on ("Your session is now active", "I've
# started your check-in", "you're being tracked"). It isn't until they tap
# Start. A few words may come between, but not punctuation, so "When should
# the session end? Back by 9" isn't caught.
_STARTED = re.compile(
    r"\b(?:session|check-?in|timer)(?:\s+\w+){0,3}\s+"
    r"(?:started|active|running|live|underway|begun)\b"
    r"|\b(?:started|starting|activated|began)\s+(?:your|the)\s+(?:session|check-?in|timer)\b"
    r"|\bbeing tracked\b|\btracking you\b",
    re.I,
)
# Words that change an earlier answer ("actually Sam's place").
_CHANGE = re.compile(r"\b(?:actually|instead|changed?|rather|no wait|not\s+\w+\s+anymore)\b", re.I)


def _is_place(place: str | None) -> bool:
    return bool(place) and not _NO_PLACE.match(place) and not _VAGUE_PLACE.match(place)


@dataclass
class Draft:
    destination: str | None = None
    return_by: datetime | None = None


@dataclass
class Turn:
    reply: str
    draft: Draft
    # Answer buttons for the reply (tapping one sends its text).
    options: list[str] = field(default_factory=list)
    # The draft is ready: open the Start Session form, filled in.
    done: bool = False
    # "ai" (the agent answered) or "basic" (the built-in version).
    source: str = "ai"


@dataclass
class Context:
    """What the tools may read: never more than the person's own data."""

    now: datetime  # the phone's local time
    time_zone: str | None
    user_texts: list[str]
    circle: list[str]  # Circle members' names
    past_trips: list[dict]  # recent sessions, newest first


# ----- The conversation -----


def chat(messages: list[dict], draft: Draft, context: Context) -> Turn:
    """Answer the person's latest message. `messages` alternate "user" and
    "assistant" ({"role", "text"}), ending with the person's message."""
    draft = check_draft(draft, context)
    latest = messages[-1]["text"]
    # "actually Sam's place": a new answer replaces the old one.
    correcting = bool(_CHANGE.search(latest))

    # 1. The built-in Plan reader reads every message first.
    plan = plans.read_plan(_CHANGE.sub(" ", latest), context.now, context.time_zone, use_ai=False)
    if plan.choices:
        # "Back by 11": AM or PM? Asked by code, never guessed by a model.
        return Turn(
            reply="Did you mean morning or night?",
            draft=draft,
            options=[f"Back by {plans._say(when, context.now)}" for when in plan.choices],
            source="basic",
        )
    if plan.return_by:
        draft.return_by = plan.return_by
    if (
        (correcting or _names_a_place(latest, messages))
        and plan.destination
        and not _NO_PLACE.match(latest.strip())
    ):
        place = _without_company(plan.destination)
        if _is_place(place):
            draft.destination = place

    # Nothing missing (e.g. "Dinner at Joe's, back by 9pm"): ready, without
    # waiting for the model.
    if draft.return_by and draft.destination:
        return _ready_turn(draft, context, "basic")

    # 2. The agent decides what's next.
    turn = None
    if get_settings().ai_provider.strip().lower() == "ollama":
        turn = _agent_turn(messages, draft, context)
    # 3. No AI, or it failed: the built-in version.
    if turn is None:
        turn = basic_turn(messages, draft, context)
    # "back in 2 min": say why that time wasn't used.
    if not turn.done and plan.problem and re.search(r"5 minutes|24 hours", plan.problem):
        turn.reply = f"{plan.problem} {turn.reply}"
    return turn


def _without_company(place: str) -> str:
    """'the movies with Sam' -> 'the movies' (who you're with isn't the place)."""
    shorter = re.sub(r"\s+(?:with|w/|w)\s+.*$", "", place, flags=re.I).strip(" ,")
    return shorter or place


def _names_a_place(text: str, messages: list[dict]) -> bool:
    """Trust the reader's place only after "at", "to" or "@", or as the answer
    to "Where are you going?" (so "not sure yet" isn't read as a place)."""
    # "at" and "to" as whole words: not the start of "tonight" or "attending".
    if re.search(r"(?:^|\s)(?:(?:at|to)\s+|@\s*)\w", text, re.I):
        return True
    asked = messages[-2]["text"] if len(messages) > 1 else ""
    return bool(_WHERE.search(asked))


def check_draft(draft: Draft, context: Context) -> Draft:
    """The draft the app sent back, keeping only what's still allowed."""
    destination = (
        draft.destination if draft.destination and _said(draft.destination, context) else None
    )
    return_by = draft.return_by
    # No time zone: dropped before the subtraction, which would fail.
    if return_by is not None and (
        return_by.tzinfo is None or not plans.EARLIEST <= return_by - context.now <= plans.LATEST
    ):
        return_by = None
    return Draft(destination=destination, return_by=return_by)


def _said(place: str, context: Context) -> bool:
    """Is this place in what the person said? (So a model can't make one up.)"""
    wanted = _squash(place).removeprefix("the ")
    # Whole words only: "bar" isn't in "barbecue".
    return bool(wanted) and any(
        f" {wanted} " in f" {_squash(text)} " for text in context.user_texts
    )


def _squash(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s'&]", " ", text.lower().replace("’", "'")).split())


def _ready_turn(draft: Draft, context: Context, source: str) -> Turn:
    reply = "Ready. Check the details, then tap Start."
    if not context.circle:
        reply += " Your Circle is empty, so nobody would be alerted. Add someone first."
    return Turn(reply=reply, draft=draft, done=True, source=source)


# ----- Without AI -----

WHEN_QUESTION = "When will you be back?"
WHERE_QUESTION = "Where are you going?"


def basic_turn(messages: list[dict], draft: Draft, context: Context) -> Turn:
    """The same conversation with fixed questions."""
    if draft.return_by is None:
        return Turn(
            reply=WHEN_QUESTION,
            draft=draft,
            options=suggest_times(_kind(" ".join(context.user_texts)), context.now),
            source="basic",
        )
    if draft.destination is None and not _asked_where(messages):
        return Turn(
            reply=f"{WHERE_QUESTION} It helps your Circle find you.",
            draft=draft,
            options=["Skip"],
            source="basic",
        )
    return _ready_turn(draft, context, "basic")


def _asked_where(messages: list[dict]) -> bool:
    """Did the assistant already ask where they're going? (Asked once only.)"""
    return any(m["role"] == "assistant" and _WHERE.search(m["text"]) for m in messages[:-1])


# ----- Suggested times -----

# Hours out for each kind of plan; later ones for nights out, since a time
# that's too early alerts the Circle while you're still out.
_KINDS = {
    "night": (3, 4, 5),
    "meal": (2, 2.5, 3),
    "short": (1, 1.5, 2),
    "other": (1, 2, 3),
}
_KIND_WORDS = {
    "night": r"date|bar|club|party|concert|show|drinks|pub|festival|wedding|movie|game",
    "meal": r"dinner|lunch|brunch|breakfast|restaurant|meal|eat",
    "short": r"gym|run|walk|coffee|errand|store|shop|groceries|appointment|pick ?up|drop",
}


def _kind(text: str) -> str:
    for kind, words in _KIND_WORDS.items():
        if re.search(rf"\b(?:{words})", text, re.I):
            return kind
    return "other"


def suggest_times(kind: str, now: datetime) -> list[str]:
    """Answer buttons like "Back by 11:30 PM", rounded up to a quarter hour."""
    quarter = 15 * 60
    options = []
    for hours in _KINDS.get(kind, _KINDS["other"]):
        when = now + timedelta(hours=hours)
        seconds = math.ceil(when.timestamp() / quarter) * quarter
        when = datetime.fromtimestamp(seconds, now.tzinfo)
        if when - now <= plans.LATEST:
            options.append(f"Back by {plans._say(when, now)}")
    return options


# ----- With the AI agent (Ollama) -----

SYSTEM = """You are the trip assistant in Androyit, a personal safety app. You help someone \
set up a check-in before they go out: where they are going and when they will be back. If \
they don't check in by then, their Circle (trusted contacts) gets a text.

The app already reads places and times from every message; the current draft and suggested \
times are in the app note. Choose the next step:
1. If they named a place the draft doesn't have (or changed it), call set_place with their \
exact words.
2. If the draft has no return time, call ask with a short question about when they'll be \
back, and the suggested times as options.
3. If the draft has no place and you haven't asked yet, call ask: where are they going \
(options: "Skip").
4. When the draft has a return time, and a place or they skipped it, call finish.
You may call set_place and ask together in one reply.

Rules:
- Ask one short, warm question at a time, always with the ask tool and 1 to 4 short options.
- Never make up a place or a time. Use only what they said or the suggested times.
- Never say the session has started: they check the details and start it themselves."""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "set_place",
            "description": "Save where they are going, in their own words.",
            "parameters": {
                "type": "object",
                "properties": {"place": {"type": "string"}},
                "required": ["place"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_return_time",
            "description": "Save when they'll be back, in their exact words ('back by 11pm').",
            "parameters": {
                "type": "object",
                "properties": {"words": {"type": "string"}},
                "required": ["words"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "suggest_times",
            "description": "Return times for another kind of plan than the app guessed.",
            "parameters": {
                "type": "object",
                "properties": {"kind": {"type": "string", "enum": list(_KINDS)}},
                "required": ["kind"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_circle",
            "description": "Who would be texted if they miss the check-in.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "past_trips",
            "description": "Their recent sessions: where, how long, and if they ran late.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask",
            "description": "Ask them one short question, with 1 to 4 short answer options.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question", "options"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "The draft is ready for them to check and start.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def _note(draft: Draft, context: Context) -> str:
    when = plans._say(draft.return_by, context.now) if draft.return_by else "none yet"
    note = (
        f"App note. Time now: {context.now:%A %I:%M %p}. "
        f"Draft: place = {draft.destination or 'none yet'}; back by = {when}."
    )
    if draft.return_by is None:
        times = suggest_times(_kind(" ".join(context.user_texts)), context.now)
        note += f" Suggested times: {json.dumps(times)}."
    return note


def _agent_turn(messages: list[dict], draft: Draft, context: Context) -> Turn | None:
    """The agent's answer, or None to use the built-in version."""
    history: list[dict] = [{"role": "system", "content": SYSTEM}]
    for message in messages[:-1]:
        history.append({"role": message["role"], "content": message["text"]})
    # The note goes with the message, not in a system message: the model
    # folds those into its instructions, so Ollama couldn't reuse the
    # instructions it already read (17 s more per message on a laptop CPU).
    history.append(
        {"role": "user", "content": f"{messages[-1]['text']}\n\n({_note(draft, context)})"}
    )
    deadline = clock.monotonic() + TURN_SECONDS

    for _ in range(MAX_STEPS):
        reply = _ask_ollama(history, deadline)
        if reply is None:
            return None
        calls = reply.get("tool_calls") or []
        if not calls:
            # A plain answer has no answer buttons: the fixed question instead.
            return None
        history.append(reply)
        for call in calls:
            name, args = _call_parts(call)
            if name == "ask":
                if _WHERE.search(str(args.get("question"))) and (
                    draft.destination or _asked_where(messages)
                ):
                    # Asked once is enough: "Skip" means skip.
                    result = "Not asked: you already asked where. Ask about the time or finish."
                else:
                    turn = _ask_turn(args, draft)
                    if turn:
                        return turn
                    result = "Not asked: give a short question and 1 to 4 short options."
            elif name == "finish":
                if draft.return_by:
                    return _ready_turn(draft, context, "ai")
                result = "Not finished: there's no return time yet. Ask when they'll be back."
            else:
                result = run_tool(name, args, draft, context)
            history.append({"role": "tool", "tool_name": name, "content": result})
    log.warning("Trip assistant took too many steps; using the built-in version")
    return None


def run_tool(name: str, args: dict, draft: Draft, context: Context) -> str:
    """Run one tool. It can only change the draft, and only within the checks."""
    if name == "set_place":
        place = plans._clean_place(args.get("place"))
        place = _without_company(place) if place else None
        if place and place == draft.destination:
            return f"Already saved: {place}"
        if not place or not _is_place(place):
            return "Not saved: that isn't a place their Circle could look for."
        if not _said(place, context):
            return "Not saved: that place isn't in what they said. Use their words."
        draft.destination = place
        return f"Saved place: {place}"
    if name == "set_return_time":
        words = str(args.get("words") or "")
        if not words.strip() or not any(_squash(words) in _squash(t) for t in context.user_texts):
            return "Not saved: use their exact words for the time."
        plan = plans.read_plan(words, context.now, context.time_zone, use_ai=False)
        if plan.choices:
            options = " or ".join(plans._say(when, context.now) for when in plan.choices)
            return f"Not saved: unclear. Ask which they mean: {options}."
        if plan.return_by is None:
            return f"Not saved: {plan.problem}"
        draft.return_by = plan.return_by
        return f"Saved: back by {plans._say(plan.return_by, context.now)}"
    if name == "suggest_times":
        kind = args.get("kind") if args.get("kind") in _KINDS else "other"
        return "Suggested options: " + json.dumps(suggest_times(kind, context.now))
    if name == "get_circle":
        if not context.circle:
            return "Their Circle is empty: nobody would be texted. Tell them to add someone."
        return f"Circle ({len(context.circle)}): {', '.join(context.circle)}. All are texted."
    if name == "past_trips":
        return json.dumps(context.past_trips) if context.past_trips else "No past trips yet."
    return f"There's no tool called {name}."


def _ask_turn(args: dict, draft: Draft) -> Turn | None:
    question = _clean_reply(args.get("question"))
    options = args.get("options")
    if isinstance(options, str):
        options = [options]
    if not question:
        return None
    if _WHERE.search(question):
        # Only you know where you're going: no guessed places as buttons.
        return Turn(reply=question, draft=draft, options=["Skip"])
    if not isinstance(options, list):
        return None
    clean: list[str] = []
    for option in options:
        text = " ".join(str(option).split()).strip(" .")
        # No made-up places as buttons ("A restaurant", "Another place").
        if _VAGUE_PLACE.match(text):
            continue
        # Same button in other capitals ("back by 9 pm") counts once.
        if text and len(text) <= OPTION_MAX and text.lower() not in map(str.lower, clean):
            clean.append(text)
    if not clean:
        return None
    return Turn(reply=question, draft=draft, options=clean[:MAX_OPTIONS])


def _clean_reply(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = " ".join(text.split())
    if not text or len(text) > REPLY_MAX:
        return None
    # It must never tell them the session is running: it isn't until they tap Start.
    if _STARTED.search(text):
        return None
    return text


def _call_parts(call: dict) -> tuple[str, dict]:
    function = call.get("function") or {}
    args = function.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    # Small models sometimes wrap the arguments like the tool's schema.
    if isinstance(args.get("properties"), dict):
        args = args["properties"]
    return str(function.get("name") or ""), args


def warm_up() -> None:
    """Load the assistant's model now, so the first message isn't slow. Never raises."""
    settings = get_settings()
    try:
        httpx.post(
            f"{settings.ollama_url.rstrip('/')}/api/generate",
            json={"model": settings.trip_agent_model, "keep_alive": "30m"},
            timeout=180,
        )
    except httpx.HTTPError as error:
        log.warning("Couldn't load the trip assistant's model (%s)", error)


def _ask_ollama(history: list[dict], deadline: float) -> dict | None:
    settings = get_settings()
    left = deadline - clock.monotonic()
    if left <= 1:
        log.warning("Trip assistant was too slow; using the built-in version")
        return None
    try:
        response = httpx.post(
            f"{settings.ollama_url.rstrip('/')}/api/chat",
            json={
                "model": settings.trip_agent_model,
                "messages": history,
                "tools": TOOLS,
                "stream": False,
                "think": False,  # thinking only slows a small model down here
                "options": {"temperature": 0},
                "keep_alive": "30m",
            },
            timeout=left,
        )
        response.raise_for_status()
        message = response.json()["message"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        log.warning("Trip assistant couldn't reach Ollama (%s); using the built-in version", error)
        return None
    return message if isinstance(message, dict) else None
