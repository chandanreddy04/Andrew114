"""
The trip assistant: chat to plan a session (see app/trip_agent.py).
It only fills a draft; you start the session yourself on Start Session.
"""

from datetime import timedelta

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app import trip_agent
from app.cache import hit_rate_limit
from app.deps import CurrentUser, Db
from app.models import CheckIn, Contact
from app.schemas import TripChatIn, TripChatOut, TripDraft

router = APIRouter(prefix="/v1/trip-agent", tags=["trip-agent"])


@router.post("/message")
def message(body: TripChatIn, user: CurrentUser, db: Db) -> TripChatOut:
    """Your latest message (with the conversation so far) -> the assistant's reply."""
    if body.now.tzinfo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "now needs a time zone")
    if body.messages[-1].role != "user":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "End with your message")
    if hit_rate_limit(f"trip:{user.id}", 40, 600):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many messages. Fill in the form instead."
        )
    now = body.now.astimezone(trip_agent.plans._zone(body.time_zone, body.now))
    messages = [{"role": m.role, "text": m.text} for m in body.messages]
    context = trip_agent.Context(
        now=now,
        time_zone=body.time_zone,
        user_texts=[m["text"] for m in messages if m["role"] == "user"],
        circle=[c.name for c in db.scalars(select(Contact).where(Contact.user_id == user.id))],
        past_trips=_past_trips(db, user.id),
    )
    draft = trip_agent.Draft(body.draft.destination, body.draft.return_by)
    turn = trip_agent.chat(messages, draft, context)
    return TripChatOut(
        reply=turn.reply,
        options=turn.options,
        draft=TripDraft(destination=turn.draft.destination, return_by=turn.draft.return_by),
        done=turn.done,
        source="ai" if turn.source == "ai" else "basic",
    )


def _past_trips(db: Db, user_id) -> list[dict]:
    """Your last few finished sessions: where, planned length, and how late."""
    trips = []
    rows = db.scalars(
        select(CheckIn)
        .where(CheckIn.user_id == user_id, CheckIn.status != "active")
        .order_by(CheckIn.started_at.desc())
        .limit(6)
    )
    for c in rows:
        planned = round((c.return_by - c.started_at) / timedelta(minutes=1))
        trip = {"place": c.destination or "not given", "planned_minutes": planned}
        if c.ended_at:
            trip["ended_minutes_after_due"] = round(
                (c.ended_at - c.return_by) / timedelta(minutes=1)
            )
        else:
            trip["missed"] = True
        trips.append(trip)
    return trips
