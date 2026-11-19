"""
AI help for alerts, with a plain fallback for everything:

- describe_outfit: the outfit photo in words ("black hoodie, blue jeans,
  white sneakers"), written right after the photo is uploaded, so it's ready
  before any alert. If it fails, the alert still has the photo link.
- word_missed_alert: the missed check-in text, worded more clearly for the
  Circle, by Claude only (Ollama was too slow and changed facts). The AI
  never decides whether an alert goes out or who gets it, and its text is
  only used if every fact (name, time, place, outfit, links) is copied
  exactly and it adds no words of its own beyond plain ones. Otherwise, or
  with Ollama or no AI, the fixed text is sent.

Uses the same AI as plans (AI_PROVIDER: claude, ollama or none).
"""

import base64
import json
import logging
import re

import anthropic
import httpx

from app.config import get_settings

log = logging.getLogger(__name__)


def _provider() -> str:
    return get_settings().ai_provider.strip().lower()


def _json(answer: str) -> dict | None:
    try:
        fields = json.loads(answer)
    except json.JSONDecodeError:
        return None
    return fields if isinstance(fields, dict) else None


def _ask_claude(system: str, content: list[dict], schema: dict, timeout: float) -> dict | None:
    settings = get_settings()
    if not settings.anthropic_api_key:
        return None
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=timeout, max_retries=0)
    try:
        response = client.beta.messages.create(
            model=settings.ai_model,
            max_tokens=1500,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.APIError as error:
        log.warning("Claude couldn't help with the alert (%s)", error)
        return None
    if response.stop_reason != "end_turn":
        return None
    return _json(next((block.text for block in response.content if block.type == "text"), ""))


def _ask_ollama_vision(system: str, picture: str) -> str | None:
    """A plain-text answer from Ollama's vision model about the picture."""
    settings = get_settings()
    try:
        response = httpx.post(
            f"{settings.ollama_url.rstrip('/')}/api/chat",
            json={
                "model": settings.ollama_vision_model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": QUESTION, "images": [picture]},
                ],
                "stream": False,
                # A JSON answer made vision models run on for minutes; plain
                # text with a length cap doesn't. No thinking: it only slows it.
                "think": False,
                "options": {"temperature": 0, "num_predict": 80},
                "keep_alive": "30m",
            },
            timeout=settings.outfit_timeout_seconds,
        )
        response.raise_for_status()
        answer = response.json()["message"]["content"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        log.warning("Ollama couldn't describe the outfit (%s)", error)
        return None
    return answer if isinstance(answer, str) else None


# ----- The outfit photo in words -----

OUTFIT_SYSTEM = """You help a safety app. Someone took a photo of what they are wearing \
before going out, so their trusted contacts can describe them if they go missing.

List the clothes, shoes, bag, hat, glasses and other accessories the person is wearing, \
with colors, as one short comma-separated line. Most noticeable first, at most 8 items.

Only describe what is clearly visible. Never describe the face, body, skin, age, race or \
gender. If no clothing is visible, answer NONE (or null in JSON)."""
QUESTION = "What is this person wearing?"

OUTFIT_SCHEMA = {
    "type": "object",
    "properties": {"outfit": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
    "required": ["outfit"],
    "additionalProperties": False,
}

# Words that mean the model talked about the photo instead of describing it.
_NOT_AN_OUTFIT = re.compile(
    r"\b(sorry|can ?not|can't|unable|image|photo|picture|person|appears?|seems?|"
    r"skin|face|race|ethnic|male|female|man|woman|boy|girl|age[ds]?|years? old)\b",
    re.I,
)
OUTFIT_MAX = 120


def clean_outfit(text: object) -> str | None:
    """The model's outfit text, tidied, or None if it isn't a plain list of clothes."""
    if not isinstance(text, str):
        return None
    outfit = " ".join(text.split()).strip(" .,;:-\"'")
    if not 3 <= len(outfit) <= OUTFIT_MAX or len(outfit.split()) > 24:
        return None
    if _NOT_AN_OUTFIT.search(outfit) or "http" in outfit.lower():
        return None
    if outfit.lower() in {"none", "null", "n/a", "nothing", "unknown", "no clothing"}:
        return None
    return outfit[0].lower() + outfit[1:]


def describe_outfit(content: bytes, content_type: str) -> str | None:
    """The outfit photo in words, or None (no AI, slow, failed, or nothing usable)."""
    settings = get_settings()
    if not settings.ai_outfit_description:
        return None
    picture = base64.b64encode(content).decode("ascii")
    provider = _provider()
    if provider == "claude":
        fields = _ask_claude(
            OUTFIT_SYSTEM,
            [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": content_type, "data": picture},
                },
                {"type": "text", "text": QUESTION},
            ],
            OUTFIT_SCHEMA,
            settings.outfit_timeout_seconds,
        )
        return clean_outfit(fields.get("outfit")) if fields else None
    if provider == "ollama":
        return clean_outfit(_ask_ollama_vision(OUTFIT_SYSTEM, picture))
    return None


# ----- The missed check-in text, worded clearly -----

ALERT_SYSTEM = """You write the text message a safety app sends to someone's trusted \
contacts when that person did not check in by the time they promised.

Write one calm, clear text message (at most 5 short sentences) that:
1. Starts with "🚨 Androyit alert:" and says who has not checked in and when they were due.
2. Says where they were going and what they were wearing, if given.
3. Gives the links, if given, saying what each one is.
4. Says what to do: call or text them first; if there is no answer, contact people \
they might be with or go to their last known location; if you still can't reach \
them and are worried, call emergency services.

Rules:
- Copy every fact and link exactly as given, character for character.
- Never add facts, numbers, times, places or guesses that are not given.
- Never say it is probably fine, or that they need not worry or act."""

ALERT_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}

# Wording that could make someone not act on a real alert.
_PLAYS_DOWN = re.compile(
    r"probably (fine|ok|okay|safe)|(don'?t|do not|no need to|needn'?t) (worry|panic|act|call|"
    r"do anything)|nothing to worry|false alarm|ignore|just running late|likely fine",
    re.I,
)
_URL = re.compile(r"https?://\S+")
ALERT_MIN, ALERT_MAX = 60, 640


def _facts_text(facts: dict[str, str | None]) -> str:
    labels = {
        "name": "Name",
        "due": "Was due back by",
        "destination": "Was going to",
        "outfit": "Was wearing",
        "location_at": "Last known location from",
        "location_link": "Last known location (Google Maps link)",
        "details_link": "Details page with photo (link)",
    }
    return "\n".join(f"{labels[key]}: {value}" for key, value in facts.items() if value)


def check_alert_text(text: object, facts: dict[str, str | None], fixed: str) -> str | None:
    """The AI's alert text if it's safe to send, else None (the fixed text is sent)."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not ALERT_MIN <= len(text) <= ALERT_MAX or "Androyit" not in text:
        return None
    # Every fact, exactly as written.
    if any(value and value not in text for value in facts.values()):
        return None
    # No links but ours (a trailing "." is not part of the link).
    links = {value for value in facts.values() if value and value.startswith("http")}
    if any(url.rstrip(".,;:!?)") not in links for url in _URL.findall(text)):
        return None
    # No new numbers: every number must already be in the fixed text.
    if any(number not in fixed for number in re.findall(r"\d+", _URL.sub(" ", text))):
        return None
    if _PLAYS_DOWN.search(text):
        return None
    # No new words: a model can't be trusted not to make up a place or
    # clothes ("heading to the park in a blue jacket" when none was given), so
    # every word must come from the facts or the plain words below.
    allowed = _PLAIN_WORDS | _words(" ".join(value for value in facts.values() if value))
    if _words(_URL.sub(" ", text)) - allowed:
        return None
    return text


def _words(text: str) -> set[str]:
    return {word.lower() for word in re.findall(r"[A-Za-z]+", text.replace("’", "'"))}


# The words an alert may use besides the facts. No he/she: the AI can't know.
_PLAIN_WORDS = _words(
    """
    androyit alert a an the and or but if so is are was were be been has have had not no
    hasn't haven't didn't don't can't couldn't isn't wasn't t s n re ll ve d m
    to of in on at by for from with as it its this that these those
    they them their theirs themselves you your we us our
    please now first then still yet again soon right away immediately
    who what when where which why how any anyone someone somebody all
    more information info view see open check here link links page details detail photo
    picture map maps google location last known latest place
    due back expected checked check checking in out time since until before after
    can could should would will may might must
    call text message reach contact contacts trusted people person friend friends
    family try trying go going went heading headed head left leave
    was wearing wore outfit clothes dressed
    emergency services worried concerned unable answer reply respond no response
    safe safety missed promised planned plan said set return returned
    also too only just there is about up
    """
)


def word_missed_alert(facts: dict[str, str | None], fixed: str) -> str:
    """The missed check-in text worded by the AI, or the fixed text. Never raises."""
    settings = get_settings()
    if not settings.ai_alert_texts:
        return fixed
    # Only Claude: on a laptop, Ollama's small models took 9-35 s and made up
    # or changed facts in most texts, so their wording was never used anyway.
    if _provider() != "claude":
        return fixed
    try:
        fields = _ask_claude(
            ALERT_SYSTEM,
            [{"type": "text", "text": f"Facts:\n{_facts_text(facts)}"}],
            ALERT_SCHEMA,
            settings.alert_ai_timeout_seconds,
        )
    except Exception:  # noqa: BLE001 - an alert must go out whatever the AI does
        log.exception("AI alert wording failed; sending the fixed text")
        return fixed
    text = check_alert_text(fields.get("text") if fields else None, facts, fixed)
    if text is None:
        if fields:
            log.warning("AI alert text left out or changed a fact; sending the fixed text")
        return fixed
    return text
