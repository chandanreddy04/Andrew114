"""The trip assistant: an AI agent plans the session by chatting, and code
checks everything it does. Each test with a fake model tries a bad move
(a made-up place or time, finishing too early, looping) and checks it's
blocked, and that without the AI the fixed questions still work."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import trip_agent
from app.config import get_settings
from app.db import SessionLocal
from app.models import CheckIn
from app.trip_agent import Context, Draft

ZONE = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 30, 18, 0, tzinfo=ZONE)  # Monday 6:00 PM


def context(*user_texts: str, circle=("Mom", "Priya"), now=NOW) -> Context:
    return Context(
        now=now,
        time_zone="America/New_York",
        user_texts=list(user_texts),
        circle=list(circle),
        past_trips=[],
    )


def say(*texts: str) -> list[dict]:
    """A conversation: the person's messages with the assistant's in between."""
    messages = []
    for i, text in enumerate(texts):
        if i:
            messages.append({"role": "assistant", "text": "OK?"})
        messages.append({"role": "user", "text": text})
    return messages


def chat(*texts: str, draft: Draft | None = None, **kwargs) -> trip_agent.Turn:
    return trip_agent.chat(say(*texts), draft or Draft(), context(*texts, **kwargs))


# ----- Without AI (tests run with Claude and no key, so no AI) -----


def test_asks_when_with_later_times_for_a_night_out():
    turn = chat("First date tonight at The Velvet Room, not sure when I'll be back")
    assert turn.reply == trip_agent.WHEN_QUESTION
    assert turn.options == ["Back by 9:00 PM", "Back by 10:00 PM", "Back by 11:00 PM"]
    assert turn.draft.destination == "The Velvet Room"
    assert not turn.done and turn.source == "basic"


def test_tapping_a_time_finishes():
    first = chat("Date at The Velvet Room")
    turn = chat("Date at The Velvet Room", first.options[2], draft=first.draft)
    assert turn.done
    assert turn.draft.return_by == datetime(2026, 11, 30, 23, 0, tzinfo=ZONE)
    assert turn.draft.destination == "The Velvet Room"


def test_asks_where_once_and_skip_works():
    turn = chat("back by 9pm")
    assert turn.reply.startswith(trip_agent.WHERE_QUESTION)
    assert turn.options == ["Skip"]
    messages = say("back by 9pm") + [
        {"role": "assistant", "text": turn.reply},
        {"role": "user", "text": "Skip"},
    ]
    done = trip_agent.chat(messages, turn.draft, context("back by 9pm", "Skip"))
    assert done.done and done.draft.destination is None


def test_am_or_pm_is_asked_by_code():
    morning = datetime(2026, 11, 30, 10, 30, tzinfo=ZONE)
    turn = chat("gym, back by 11", now=morning)
    assert turn.options == ["Back by 11:00 AM", "Back by 11:00 PM"]
    assert turn.draft.return_by is None


def test_empty_circle_is_mentioned_when_ready():
    turn = chat("Dinner at Joe's, back by 9pm", circle=())
    assert turn.done
    assert "Circle is empty" in turn.reply


def test_draft_from_the_app_is_checked():
    # A time already passed, and a place never said, are dropped.
    draft = Draft(destination="Central Park", return_by=NOW - timedelta(minutes=10))
    turn = chat("not sure yet", draft=draft)
    assert turn.draft.destination is None and turn.draft.return_by is None


# ----- With the agent (a fake Ollama model) -----


def call(name: str, **args) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": name, "arguments": args}}],
    }


@pytest.fixture
def model(monkeypatch):
    """Replies the fake model gives, one per step; records what it was sent."""
    monkeypatch.setattr(get_settings(), "ai_provider", "ollama")
    script: list = []
    sent: list = []

    def fake(history, deadline):
        sent.append([dict(m) for m in history])
        return script.pop(0) if script else None

    monkeypatch.setattr(trip_agent, "_ask_ollama", fake)
    return script, sent


def test_agent_saves_place_then_asks(model):
    script, sent = model
    script += [
        call("set_place", place="The Velvet Room on 5th"),
        call("suggest_times", kind="night"),
        call(
            "ask",
            question="When will you be back?",
            options=["Back by 10:00 PM", "Back by 11:00 PM"],
        ),
    ]
    turn = chat("First date tonight, it's at The Velvet Room on 5th")
    assert turn.source == "ai"
    assert turn.draft.destination == "The Velvet Room on 5th"
    assert turn.reply == "When will you be back?"
    assert turn.options == ["Back by 10:00 PM", "Back by 11:00 PM"]
    # The model saw the suggested times from the tool.
    assert "Back by 9:00 PM" in sent[2][-1]["content"]


def test_made_up_place_is_not_saved(model):
    script, sent = model
    script += [
        call("set_place", place="Central Park"),
        call("ask", question="Anything else?", options=["No"]),
    ]
    turn = chat("going out tonight")
    assert turn.draft.destination is None
    assert "isn't in what they said" in sent[1][-1]["content"]


def test_made_up_time_is_not_saved(model):
    script, sent = model
    script += [
        call("set_return_time", words="back by 8pm"),
        call("ask", question="When will you be back?", options=["Back by 9:00 PM"]),
    ]
    turn = chat("dinner with Sam")
    assert turn.draft.return_by is None
    assert "exact words" in sent[1][-1]["content"]


def test_unclear_time_from_agent_goes_back_as_a_question(model):
    script, sent = model
    morning = datetime(2026, 11, 30, 10, 30, tzinfo=ZONE)
    script += [
        call("set_return_time", words="back by 11"),
        call("ask", question="11 in the morning or at night?", options=["11 AM", "11 PM"]),
    ]
    texts = ("gym", "I'll be back by 11 probably")
    turn = trip_agent.chat(say(*texts), Draft(), context(*texts, now=morning))
    # The built-in reader asked AM or PM first, without the model.
    assert turn.options == ["Back by 11:00 AM", "Back by 11:00 PM"]
    assert turn.source == "basic"
    assert sent == []


def test_agent_time_that_could_be_am_or_pm_is_not_saved(model):
    script, sent = model
    morning = datetime(2026, 11, 30, 10, 30, tzinfo=ZONE)
    script += [
        call("set_return_time", words="back by 11"),
        call("ask", question="11 in the morning or at night?", options=["11 AM", "11 PM"]),
    ]
    texts = ("gym then back by 11", "sure")
    turn = trip_agent.chat(say(*texts), Draft(), context(*texts, now=morning))
    assert turn.draft.return_by is None
    assert "Ask which they mean" in sent[1][-1]["content"]
    assert turn.options == ["11 AM", "11 PM"]


def test_finish_without_a_time_is_refused(model):
    script, sent = model
    script += [
        call("finish"),
        call("ask", question="When will you be back?", options=["Back by 9:00 PM"]),
    ]
    turn = chat("Dinner at Joe's")
    assert not turn.done
    assert "no return time yet" in sent[1][-1]["content"]


def test_finish_with_a_time_opens_the_form(model):
    script, _ = model
    script += [call("finish")]
    turn = chat("out with friends, back by 9pm")
    assert turn.done and turn.source == "ai"
    assert turn.draft.return_by == datetime(2026, 11, 30, 21, 0, tzinfo=ZONE)
    assert turn.draft.destination is None


def test_nothing_missing_is_ready_without_the_model(model):
    _, sent = model
    turn = chat("Dinner at Joe's, back by 9pm")
    assert turn.done and sent == []
    assert turn.draft.destination == "Joe's"


def test_plain_answer_without_buttons_uses_the_fixed_question(model):
    script, _ = model
    script += [{"role": "assistant", "content": "When will you be back?"}]
    turn = chat("going out")
    assert turn.source == "basic" and turn.options


def test_endless_tool_calls_stop(model):
    script, sent = model
    script += [call("past_trips")] * 20
    turn = chat("going out")
    assert len(sent) == trip_agent.MAX_STEPS
    assert turn.source == "basic" and turn.reply == trip_agent.WHEN_QUESTION


def test_ollama_down_uses_fixed_questions(model):
    turn = chat("Dinner at Joe's")  # the script is empty: no answer
    assert turn.source == "basic" and turn.reply == trip_agent.WHEN_QUESTION


def test_bad_ask_and_unknown_tool(model):
    script, sent = model
    script += [
        call("start_session"),
        call("ask", question="When?", options=[]),
        call("ask", question="When will you be back?", options=["x" * 80, "Back by 9:00 PM"]),
    ]
    turn = chat("out")
    assert "no tool called start_session" in sent[1][-1]["content"]
    assert turn.options == ["Back by 9:00 PM"]


def test_reply_saying_session_started_is_not_used(model):
    script, _ = model
    script += [{"role": "assistant", "content": "Great, your session has started!"}]
    turn = chat("out tonight")
    assert turn.source == "basic"
    assert "started" not in turn.reply


def test_circle_and_past_trips_tools():
    ctx = context("hi", circle=())
    assert "empty" in trip_agent.run_tool("get_circle", {}, Draft(), ctx)
    assert trip_agent.run_tool("past_trips", {}, Draft(), ctx) == "No past trips yet."


# ----- The API -----


def body(*texts: str, **extra) -> dict:
    return {
        "messages": say(*texts),
        "now": (datetime.now(ZONE) + timedelta(seconds=1)).isoformat(),
        "time_zone": "America/New_York",
        **extra,
    }


def test_api_chat(client, user):
    r = client.post("/v1/trip-agent/message", json=body("Dinner at Joe's"), headers=user["headers"])
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["reply"] == trip_agent.WHEN_QUESTION
    assert len(data["options"]) == 3
    assert data["draft"]["destination"] == "Joe's"
    assert data["done"] is False and data["source"] == "basic"

    r = client.post(
        "/v1/trip-agent/message",
        json=body("Dinner at Joe's", data["options"][0], draft=data["draft"]),
        headers=user["headers"],
    )
    data = r.json()
    assert data["done"] is True and data["draft"]["return_by"]
    # Nothing was started.
    with SessionLocal() as db:
        assert db.scalars(select(CheckIn)).first() is None


def test_api_needs_login_and_your_message_last(client, user):
    assert client.post("/v1/trip-agent/message", json=body("hi")).status_code == 401
    bad = body("hi")
    bad["messages"].append({"role": "assistant", "text": "hello"})
    r = client.post("/v1/trip-agent/message", json=bad, headers=user["headers"])
    assert r.status_code == 422


def test_api_rate_limit(client, user):
    for _ in range(40):
        client.post("/v1/trip-agent/message", json=body("hi"), headers=user["headers"])
    r = client.post("/v1/trip-agent/message", json=body("hi"), headers=user["headers"])
    assert r.status_code == 429


def test_who_you_are_with_is_not_the_place():
    turn = chat("Going to the movies with Sam")
    assert turn.draft.destination in ("the movies", "movies")
    assert trip_agent._without_company("Joe's Bar and Grill") == "Joe's Bar and Grill"


# ----- Found with the real model (see the scenario run) -----


def test_changing_your_mind_replaces_the_place():
    first = chat("dinner at Joe's")
    assert first.draft.destination == "Joe's"
    turn = chat("dinner at Joe's", "actually Sam's place, back by 11pm", draft=first.draft)
    assert turn.done
    assert turn.draft.destination == "Sam's place"
    assert turn.draft.return_by == datetime(2026, 11, 30, 23, 0, tzinfo=ZONE)


def test_vague_answers_are_not_places(model):
    script, sent = model
    script += [
        call(
            "ask",
            question="Where are you going?",
            options=["Skip", "A restaurant", "A friend's place", "Another place"],
        )
    ]
    turn = chat("not sure yet")
    assert turn.options == ["Skip"]  # no made-up places as buttons
    messages = say("not sure yet") + [
        {"role": "assistant", "text": "Where are you going?"},
        {"role": "user", "text": "Another place"},
    ]
    script += [call("set_place", place="Another place"), call("finish")]
    turn = trip_agent.chat(messages, Draft(), context("not sure yet", "Another place"))
    assert turn.draft.destination is None
    # What the model was told after set_place.
    told = [m["content"] for m in sent[-1] if m["role"] == "tool"]
    assert any("isn't a place" in result for result in told)
    assert not turn.done  # still no return time


def test_where_is_asked_only_once(model):
    script, sent = model
    script += [call("ask", question="Where are you going?", options=["Skip"])] * 10
    messages = say("going somewhere fun") + [
        {"role": "assistant", "text": "Where are you going?"},
        {"role": "user", "text": "Skip"},
    ]
    turn = trip_agent.chat(messages, Draft(), context("going somewhere fun", "Skip"))
    assert turn.reply == trip_agent.WHEN_QUESTION
    assert "already asked where" in sent[1][-1]["content"]


def test_too_soon_says_why():
    turn = chat("coffee, back in 2 min")
    assert turn.reply.startswith("That's less than 5 minutes from now.")
    assert turn.options and turn.draft.return_by is None


def test_place_question_in_other_words_counts_as_asking_where(model):
    script, sent = model
    script += [
        call("ask", question="What's the name of the place you're going to?", options=["Skip"])
    ] * 6
    messages = say("not sure yet") + [
        {"role": "assistant", "text": "Where are you going?"},
        {"role": "user", "text": "Back by 9:00 PM"},
    ]
    turn = trip_agent.chat(messages, Draft(), context("not sure yet", "Back by 9:00 PM"))
    assert turn.done and turn.draft.destination is None


def test_where_question_only_offers_skip(model):
    script, _ = model
    script += [call("ask", question="Where are you going?", options=["The grocery store", "Skip"])]
    turn = chat("not sure yet")
    assert turn.options == ["Skip"]


def test_at_and_to_must_be_whole_words():
    assert trip_agent._names_a_place("Dinner at Joe's", say("Dinner at Joe's"))
    assert trip_agent._names_a_place("Coffee @joes", say("Coffee @joes"))
    for text in ("Drinks tonight", "Gym, back tomorrow", "attending a wedding"):
        assert not trip_agent._names_a_place(text, say(text))
    assert chat("attending a wedding").draft.destination is None


def test_time_without_time_zone_is_dropped_not_an_error():
    draft = Draft(return_by=datetime(2026, 11, 30, 21, 0))  # no time zone
    turn = chat("not sure yet", draft=draft)
    assert turn.draft.return_by is None
    assert turn.reply == trip_agent.WHEN_QUESTION


def test_place_must_be_whole_words_they_said():
    said = context("barbecue at home", "Dinner at Joe’s Pizza")
    assert not trip_agent._said("bar", said)
    assert trip_agent._said("Joe's Pizza", said)
    assert trip_agent._said("pizza", said)


@pytest.mark.parametrize(
    "text",
    [
        "Your session is now active.",
        "Your session has been started.",
        "I've started your check-in. Anything else?",
        "You're all set and being tracked now.",
        "Your check-in timer is running!",
    ],
)
def test_more_ways_of_saying_session_started_are_not_used(text):
    assert trip_agent._clean_reply(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "When will you be back?",
        "When should the session end? Pick a time.",
        "Your check-in starts when you tap Start. When will you be back?",
    ],
)
def test_ordinary_questions_are_still_used(text):
    assert trip_agent._clean_reply(text) == text


def test_where_question_with_only_vague_buttons_still_offers_skip(model):
    script, _ = model
    script += [
        call("ask", question="Where are you going?", options=["A restaurant", "Another place"])
    ]
    turn = chat("not sure yet")
    assert turn.options == ["Skip"] and turn.source == "ai"


def test_same_button_in_other_capitals_counts_once(model):
    script, _ = model
    script += [
        call(
            "ask",
            question="When will you be back?",
            options=["Back by 9:00 PM", "back by 9:00 pm", "Back by 10:00 PM"],
        )
    ]
    turn = chat("not sure yet")
    assert turn.options == ["Back by 9:00 PM", "Back by 10:00 PM"]
