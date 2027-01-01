"""
introduction_delivery.py — the server delivers introductions (migration 063).

"Let introductions come to you … receive introductions by push notification
and email. No swiping needed." (Membership copy; handoff 10C.4). Matching runs
in the database: public.deliver_introductions(uid) picks and records new
introductions for one member with exactly the rules get_introductions uses
(eligibility, preferences, blocks, exes, official status, tier_config
allowance). This job runs it for every member who has Connect switched on and
introductions not paused, then tells members about new people:

  * In-app: since migration 079 the database writes one `match_available`
    notification per new introduction, whatever created it (this job, the
    app on open, an upgrade opening new slots). Before 079 this job inserts
    one generic notification itself.
  * Push: every unread `match_available` notification not yet pushed
    (notifications.pushed_at, 079) gets one push per member per run
    (OneSignal; respects notify_push_enabled and the admin push copy, generic
    lock-screen text, opens Connect → Introductions), then is stamped.
    Introductions the member got by opening the app are stamped by 079 at
    once — they were in the app.
  * Email: the daily email nudge (cron_daily_email.py) emails members about
    introduction notifications still unread after a few hours.

On by default; ENABLE_INTRO_DELIVERY=false turns it off. Runs hourly (UTC,
override INTRO_DELIVERY_CRON or Admin → Jobs) so a new eligible member or an
upgrade reaches people the same hour, not the next morning.
INTRO_DELIVERY_MAX caps members per run (default 5000). Before 063 is applied
the RPC is missing and the run is a logged no-op.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from supabase_client import SUPABASE_KEY, SUPABASE_URL

logger = logging.getLogger(__name__)

REST = f"{SUPABASE_URL}/rest/v1"
HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json",
}
PAGE = 1000

TITLE = "New introductions are ready"
BODY = "Open CheriPic to meet them."
URL = "/#/matching"
# Unpushed introduction notifications older than this are left alone (the
# in-app inbox and the email nudge carry them).
UNPUSHED_LOOKBACK_HOURS = 48
DEFAULT_CRON = "0 * * * *"  # hourly, UTC


def delivery_enabled() -> bool:
    raw = (os.getenv("ENABLE_INTRO_DELIVERY") or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


async def _max_members() -> int:
    from app_config import get_int

    return max(1, await get_int("intro_delivery_max", env_key="INTRO_DELIVERY_MAX", default=5000))


def wants_introductions(bio: Any) -> bool:
    """Connect switched on and introductions not paused (same rule as
    connect_visible(uid, true); the RPC re-checks everything)."""
    b = bio
    if isinstance(b, str):
        try:
            b = json.loads(b)
        except ValueError:
            return False
    if not isinstance(b, dict) or b.get("connect_active") is not True:
        return False
    return b.get("intros_paused") is not True


async def _members(client: httpx.AsyncClient, limit: int) -> list[str]:
    out: list[str] = []
    offset = 0
    while len(out) < limit:
        r = await client.get(
            f"{REST}/user_profiles",
            params={"select": "user_id,bio", "bio": "ilike.*connect_active*",
                    "order": "user_id.asc", "limit": str(PAGE), "offset": str(offset)},
            headers=HEADERS,
        )
        r.raise_for_status()
        rows = r.json() or []
        out.extend(row["user_id"] for row in rows if row.get("user_id") and wants_introductions(row.get("bio")))
        if len(rows) < PAGE:
            break
        offset += PAGE
    return out[:limit]


async def _deliver(client: httpx.AsyncClient, user_id: str) -> Optional[int]:
    """New introductions for one member; None when 063 isn't deployed."""
    r = await client.post(f"{REST}/rpc/deliver_introductions", json={"p_user": user_id}, headers=HEADERS)
    if r.status_code == 404 or (r.status_code >= 400 and "PGRST202" in r.text):
        return None
    r.raise_for_status()
    try:
        return int(r.json() or 0)
    except (TypeError, ValueError):
        return 0


async def _copy() -> Optional[dict[str, Any]]:
    """Admin push copy for match_available; None = push turned off in the admin panel."""
    from notification_copy import push_template

    return await push_template("match_available", {"title": TITLE, "body": BODY, "url": URL, "dedup_window_hours": 20})


async def _push(user_id: str, added: int, copy: Optional[dict[str, Any]]) -> bool:
    if copy is None:
        return False
    try:
        from push_notifications import send_push_notification

        title, body = copy.get("title", TITLE), copy.get("body", BODY)
        if added > 1 and body == BODY:
            body = f"{added} new people are ready to meet. Open CheriPic to see them."
        # This job decides who still needs telling (pushed_at), so the push
        # layer's per-campaign dedup must not swallow a genuinely new one.
        return bool(await send_push_notification(
            user_id=user_id, title=title, body=body, campaign="match_available",
            url=copy.get("url") or URL, data={"added": added}, dedup_window_hours=0,
        ))
    except Exception as e:
        logger.warning("[intro-delivery] push failed for a member: %r", e)
        return False


async def _legacy_notify(client: httpx.AsyncClient, user_id: str, added: int, copy: Optional[dict[str, Any]]) -> None:
    """Before 079: one generic in-app row + a push (the old behaviour)."""
    title, body = (copy or {}).get("title", TITLE), (copy or {}).get("body", BODY)
    try:
        await client.post(
            f"{REST}/notifications",
            json={"user_id": user_id, "type": "match_available", "title": title, "body": body},
            headers={**HEADERS, "Prefer": "return=minimal"},
        )
    except Exception as e:
        logger.warning("[intro-delivery] notification insert failed for a member: %r", e)
    await _push(user_id, added, copy)


async def _unpushed(client: httpx.AsyncClient) -> Optional[dict[str, list[str]]]:
    """user_id → ids of unread introduction notifications not pushed yet.
    None when notifications.pushed_at doesn't exist (079 not applied)."""
    since = (datetime.now(timezone.utc) - timedelta(hours=UNPUSHED_LOOKBACK_HOURS)).isoformat()
    out: dict[str, list[str]] = {}
    offset = 0
    while True:
        r = await client.get(
            f"{REST}/notifications",
            params={"select": "id,user_id", "type": "eq.match_available", "read_at": "is.null",
                    "pushed_at": "is.null", "created_at": f"gte.{since}",
                    "order": "created_at.asc", "limit": str(PAGE), "offset": str(offset)},
            headers=HEADERS,
        )
        if r.status_code >= 400 and ("42703" in r.text or "pushed_at" in r.text):
            return None
        r.raise_for_status()
        rows = r.json() or []
        for row in rows:
            if row.get("user_id") and row.get("id"):
                out.setdefault(row["user_id"], []).append(row["id"])
        if len(rows) < PAGE:
            return out
        offset += PAGE


async def _mark_pushed(client: httpx.AsyncClient, ids: list[str]) -> None:
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            await client.patch(
                f"{REST}/notifications",
                params={"id": f"in.({','.join(chunk)})"},
                json={"pushed_at": datetime.now(timezone.utc).isoformat()},
                headers={**HEADERS, "Prefer": "return=minimal"},
            )
        except Exception as e:
            logger.warning("[intro-delivery] could not stamp pushed_at: %r", e)


async def run_intro_delivery() -> dict[str, int]:
    counts = {"members": 0, "delivered_members": 0, "introductions": 0, "pushed_members": 0, "errors": 0}
    async with httpx.AsyncClient(timeout=30.0) as client:
        copy = await _copy()
        # 079 applied? Then the database writes the in-app rows and pushed_at
        # tracks who has been told; otherwise fall back to the old behaviour.
        tracked = await _unpushed(client) is not None
        members = await _members(client, await _max_members())
        counts["members"] = len(members)
        for uid in members:
            try:
                added = await _deliver(client, uid)
            except Exception as e:
                counts["errors"] += 1
                logger.warning("[intro-delivery] delivery failed for a member: %r", e)
                continue
            if added is None:
                logger.info("[intro-delivery] deliver_introductions not deployed (migration 063) — skipped")
                break
            if added > 0:
                counts["delivered_members"] += 1
                counts["introductions"] += added
                if not tracked:
                    await _legacy_notify(client, uid, added, copy)
        if tracked:
            # Everyone with new, unread, un-pushed introductions — from this
            # run, the app, or an upgrade — gets one push.
            pending = await _unpushed(client) or {}
            for uid, ids in pending.items():
                if await _push(uid, len(ids), copy):
                    counts["pushed_members"] += 1
                # Stamp even when push is off / no device: the in-app row and
                # the email nudge still carry it, and we never retry forever.
                await _mark_pushed(client, ids)
    logger.info("[intro-delivery] done %s", counts)
    return counts


def schedule(scheduler) -> bool:
    if not delivery_enabled():
        return False
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        run_intro_delivery,
        CronTrigger.from_crontab((os.getenv("INTRO_DELIVERY_CRON") or DEFAULT_CRON).strip(), timezone="UTC"),
        id="intro_delivery",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
        replace_existing=True,
    )
    logger.info("Introduction delivery job armed.")
    return True
