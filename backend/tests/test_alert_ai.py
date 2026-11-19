"""AI help for alerts: the outfit in words, and clearer missed check-in texts.

The AI only ever changes wording. Every test here checks that a wrong, slow
or missing AI still sends the fixed text with all the facts.
"""

import uuid

import httpx
import pytest

from app import alert_ai, sms
from app.config import get_settings
from app.db import SessionLocal
from app.models import SessionPhoto
from tests.test_api import add_contact, make_overdue, sweep
from tests.test_sessions import JPEG, start, token_of

FACTS = {
    "name": "Alex",
    "due": "9:30 PM EDT",
    "destination": "Central Park",
    "outfit": "black hoodie, blue jeans",
    "location_at": "9:05 PM EDT",
    "location_link": "https://www.google.com/maps/search/?api=1&query=40.78,-73.97",
    "details_link": "https://api.example.com/s/abcdefghijklmnopqrstuvwxyz",
}
GOOD = (
    "🚨 Androyit alert: Alex hasn't checked in and was due back by 9:30 PM EDT. "
    "They went to Central Park wearing black hoodie, blue jeans. Last known location "
    "at 9:05 PM EDT: https://www.google.com/maps/search/?api=1&query=40.78,-73.97 "
    "Photo and details: https://api.example.com/s/abcdefghijklmnopqrstuvwxyz. "
    "Please call or text Alex now. If there's no answer and you're worried, "
    "call emergency services."
)


def fixed() -> str:
    from app.alerts import missed_message

    return missed_message(FACTS)


# ----- Checking the AI's alert text -----


def test_good_ai_text_is_used():
    assert alert_ai.check_alert_text(GOOD, FACTS, fixed()) == GOOD


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (("9:30 PM", "10:30 PM"), "changed time"),
        (("Central Park", "the park"), "changed place"),
        (("black hoodie, blue jeans", "a hoodie"), "changed outfit"),
        (("query=40.78,-73.97", "query=40.7,-73.9"), "changed map link"),
        (("abcdefghijklmnopqrstuvwxyz", "abc"), "changed details link"),
        (("Please call", "Call 911 or call"), "new number"),
        (("Please call", "See https://evil.example.com and call"), "new link"),
        (("Please call", "It's probably fine, but call"), "plays it down"),
        (("Please call", "No need to panic. Call"), "plays it down"),
        (("Androyit alert", "Alert"), "no app name"),
    ],
)
def test_ai_text_with_a_wrong_fact_is_not_used(change, why):
    text = GOOD.replace(*change)
    assert text != GOOD
    assert alert_ai.check_alert_text(text, FACTS, fixed()) is None, why


def test_too_long_or_empty_ai_text_is_not_used():
    assert alert_ai.check_alert_text(GOOD + " Stay calm." * 60, FACTS, fixed()) is None
    assert alert_ai.check_alert_text("", FACTS, fixed()) is None
    assert alert_ai.check_alert_text(None, FACTS, fixed()) is None


def test_no_ai_sends_the_fixed_text():
    # Tests run with Claude and no key, so there's no AI.
    assert alert_ai.word_missed_alert(FACTS, fixed()) == fixed()


def test_ai_turned_off_sends_the_fixed_text(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_alert_texts", False)
    monkeypatch.setattr(alert_ai, "_ask_claude", lambda *a: {"text": GOOD})
    assert alert_ai.word_missed_alert(FACTS, fixed()) == fixed()


def test_ai_error_sends_the_fixed_text(monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(alert_ai, "_ask_claude", broken)
    assert alert_ai.word_missed_alert(FACTS, fixed()) == fixed()


def test_ollama_never_words_alerts(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_provider", "ollama")

    def no_call(*args, **kwargs):
        raise AssertionError("Ollama must not be asked")

    monkeypatch.setattr(httpx, "post", no_call)
    assert alert_ai.word_missed_alert(FACTS, fixed()) == fixed()


def test_claude_text_used_when_it_checks_out(monkeypatch):
    monkeypatch.setattr(alert_ai, "_ask_claude", lambda *a: {"text": GOOD})
    assert alert_ai.word_missed_alert(FACTS, fixed()) == GOOD


# What llama3.2 really wrote for a session with no place and no photo.
MADE_UP = (
    "Androyit alert: Priya was due back by 11:00 PM EST. She was heading to the park "
    "wearing a blue jacket. For more information, check out the details page with photo: "
    "https://api.example.com/s/zyxwvutsrqponmlkjihgfedcba987"
)


def test_made_up_place_and_clothes_are_caught():
    from app.alerts import missed_message

    facts = dict.fromkeys(FACTS)
    facts.update(
        name="Priya",
        due="11:00 PM EST",
        details_link="https://api.example.com/s/zyxwvutsrqponmlkjihgfedcba987",
    )
    plain = missed_message(facts)
    assert alert_ai.check_alert_text(MADE_UP, facts, plain) is None
    # Without the made-up parts, "She" is still a guess.
    honest = MADE_UP.replace(" heading to the park wearing a blue jacket", " out")
    assert alert_ai.check_alert_text(honest, facts, plain) is None
    assert alert_ai.check_alert_text(honest.replace("She", "They"), facts, plain)


def test_fixed_text_has_every_fact():
    text = fixed()
    for value in FACTS.values():
        assert value in text


# ----- The outfit in words -----


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Black hoodie, blue jeans, white sneakers.", "black hoodie, blue jeans, white sneakers"),
        ("  red   dress , gold earrings ", "red dress , gold earrings"),
        ("Sorry, I can't describe people.", None),
        ("The person appears to be wearing a coat", None),
        ("A young woman in a blue coat", None),
        ("blue coat " * 30, None),
        ("", None),
        ("NONE", None),
        ("null", None),
        (None, None),
        (42, None),
    ],
)
def test_clean_outfit(answer, expected):
    assert alert_ai.clean_outfit(answer) == expected


def test_outfit_sent_to_ollama_as_a_picture(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_provider", "ollama")
    sent = {}

    def fake_post(url, json, timeout):
        sent.update(url=url, body=json)
        return httpx.Response(
            200,
            json={"message": {"content": "Green raincoat, black boots."}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    assert alert_ai.describe_outfit(JPEG, "image/jpeg") == "green raincoat, black boots"
    assert sent["url"].endswith("/api/chat")
    assert sent["body"]["model"] == get_settings().ollama_vision_model
    assert sent["body"]["messages"][1]["images"]


def test_outfit_turned_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_outfit_description", False)
    monkeypatch.setattr(alert_ai, "_ask_claude", lambda *a: {"outfit": "red hat"})
    assert alert_ai.describe_outfit(JPEG, "image/jpeg") is None


# ----- End to end: upload, describe, miss, alert -----


def upload(client, user, check_in_id):
    r = client.put(
        f"/v1/check-ins/{check_in_id}/photo",
        files={"photo": ("a.jpg", JPEG, "image/jpeg")},
        headers=user["headers"],
    )
    assert r.status_code == 204


def outfit_of(check_in_id: str) -> str | None:
    with SessionLocal() as db:
        return db.get(SessionPhoto, uuid.UUID(check_in_id)).outfit_description


def test_outfit_in_alert_and_details_page(client, user, monkeypatch):
    monkeypatch.setattr(alert_ai, "describe_outfit", lambda *a: "yellow <b>raincoat</b>")
    add_contact(client, user)
    check_in_id = start(client, user)
    upload(client, user, check_in_id)
    assert outfit_of(check_in_id) == "yellow <b>raincoat</b>"

    make_overdue(check_in_id)
    sweep()
    assert "Wearing: yellow <b>raincoat</b>." in sms.console_outbox[-1][1]
    page = client.get(f"/s/{token_of(check_in_id)}").text
    assert "yellow &lt;b&gt;raincoat&lt;/b&gt;" in page  # escaped on the page


def test_new_photo_clears_the_old_outfit(client, user, monkeypatch):
    answers = iter(["red coat", None])
    monkeypatch.setattr(alert_ai, "describe_outfit", lambda *a: next(answers))
    check_in_id = start(client, user)
    upload(client, user, check_in_id)
    assert outfit_of(check_in_id) == "red coat"
    upload(client, user, check_in_id)  # this one couldn't be described
    assert outfit_of(check_in_id) is None


def test_outfit_ai_crash_keeps_the_photo(client, user, monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(alert_ai, "describe_outfit", broken)
    check_in_id = start(client, user)
    upload(client, user, check_in_id)
    assert outfit_of(check_in_id) is None
    status = client.get(f"/v1/check-ins/{check_in_id}", headers=user["headers"]).json()
    assert status["has_photo"] is True


def test_ai_worded_alert_is_sent(client, user, monkeypatch):
    seen = {}

    def ai(facts, fixed_text):
        seen.update(facts)
        return "🚨 Androyit alert (AI worded)"

    monkeypatch.setattr(alert_ai, "word_missed_alert", ai)
    client.put("/v1/me", json={"display_name": "Alex"}, headers=user["headers"])
    add_contact(client, user)
    check_in_id = start(client, user, destination="Central Park")
    make_overdue(check_in_id)
    sweep()
    assert sms.console_outbox[-1][1] == "🚨 Androyit alert (AI worded)"
    assert seen["name"] == "Alex" and seen["destination"] == "Central Park"
    # Sent once, even when the sweep runs again.
    count = len(sms.console_outbox)
    sweep()
    assert len(sms.console_outbox) == count


def test_alert_still_sent_when_wording_crashes(client, user, monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(alert_ai, "_ask_claude", broken)
    add_contact(client, user)
    check_in_id = start(client, user, destination="Central Park")
    make_overdue(check_in_id)
    sweep()
    assert "They were going to Central Park" in sms.console_outbox[-1][1]
