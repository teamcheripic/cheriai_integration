"""
F9 · Server delivery of introductions (migration 063 + introduction_delivery).
Supabase is respx-mocked; push is stubbed. No network.
"""

import os

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "service-test-key")
os.environ.setdefault("SUPABASE_ANON_KEY", "anon-test-key")
os.environ.setdefault("OPENAI_API_KEY", "test-openai-key")
os.environ.setdefault("ONESIGNAL_APP_ID", "")
os.environ.setdefault("ONESIGNAL_REST_API_KEY", "")

import json

import httpx
import pytest
import respx

import introduction_delivery as d
import push_notifications

A = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"
C = "33333333-3333-3333-3333-333333333333"


@pytest.fixture
def pushes(monkeypatch):
    sent = []

    async def fake(**kw):
        sent.append(kw)
        return True

    monkeypatch.setattr(push_notifications, "send_push_notification", fake)
    return sent


def test_wants_introductions():
    assert d.wants_introductions('{"connect_active": true}') is True
    assert d.wants_introductions({"connect_active": True, "intros_paused": True}) is False
    assert d.wants_introductions('{"connect_active": false}') is False
    assert d.wants_introductions("not json") is False


PRE_079 = httpx.Response(400, json={"code": "42703", "message": "column notifications.pushed_at does not exist"})


def _members_and_rpc(added_for):
    respx.get(f"{d.REST}/user_profiles").mock(return_value=httpx.Response(200, json=[
        {"user_id": A, "bio": '{"connect_active": true}'},
        {"user_id": B, "bio": '{"connect_active": true, "intros_paused": true}'},  # paused: not called
        {"user_id": C, "bio": '{"connect_active": true}'},
    ]))
    calls = []

    def deliver(request):
        uid = json.loads(request.content)["p_user"]
        calls.append(uid)
        return httpx.Response(200, json=added_for.get(uid, 0))

    respx.post(f"{d.REST}/rpc/deliver_introductions").mock(side_effect=deliver)
    return calls


@respx.mock
async def test_before_079_job_writes_one_row_and_pushes_members_who_got_someone(pushes):
    calls = _members_and_rpc({A: 2})
    respx.get(f"{d.REST}/notifications").mock(return_value=PRE_079)
    notes = respx.post(f"{d.REST}/notifications").mock(return_value=httpx.Response(201))
    out = await d.run_intro_delivery()
    assert calls == [A, C]
    assert out == {"members": 2, "delivered_members": 1, "introductions": 2, "pushed_members": 0, "errors": 0}
    row = json.loads(notes.calls.last.request.content)
    assert row["user_id"] == A and row["type"] == "match_available"
    # Generic copy: no names on the lock screen.
    assert [p["campaign"] for p in pushes] == ["match_available"] and pushes[0]["user_id"] == A
    assert pushes[0]["url"] == "/#/matching"


@respx.mock
async def test_after_079_every_unpushed_introduction_is_pushed_once_and_stamped(pushes):
    """The database wrote the in-app rows (job, app open, upgrade); the job
    pushes each member once — including introductions it did not create —
    and never writes duplicate rows."""
    _members_and_rpc({A: 1})
    polls = []

    def unpushed(request):
        polls.append(1)
        if len(polls) == 1:  # before delivery: 079 is there
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[
            {"id": "n1", "user_id": A},  # from this run
            {"id": "n2", "user_id": C},  # created outside this run (e.g. slots opened by an upgrade)
            {"id": "n3", "user_id": C},
        ])

    respx.get(f"{d.REST}/notifications").mock(side_effect=unpushed)
    notes = respx.post(f"{d.REST}/notifications").mock(return_value=httpx.Response(201))
    stamp = respx.patch(f"{d.REST}/notifications").mock(return_value=httpx.Response(204))
    out = await d.run_intro_delivery()
    assert not notes.called  # the database writes the in-app rows now
    assert sorted(p["user_id"] for p in pushes) == [A, C]
    two = next(p for p in pushes if p["user_id"] == C)
    assert two["data"] == {"added": 2} and "2 new people" in two["body"]
    assert all(p["dedup_window_hours"] == 0 for p in pushes)
    stamped = " ".join(str(c.request.url) for c in stamp.calls)
    assert "n1" in stamped and "n2" in stamped and "n3" in stamped
    assert out["pushed_members"] == 2 and out["introductions"] == 1


@respx.mock
async def test_after_079_nothing_new_means_no_push(pushes):
    _members_and_rpc({})
    respx.get(f"{d.REST}/notifications").mock(return_value=httpx.Response(200, json=[]))
    out = await d.run_intro_delivery()
    assert pushes == [] and out["pushed_members"] == 0


@respx.mock
async def test_missing_rpc_is_a_noop(pushes):
    respx.get(f"{d.REST}/user_profiles").mock(return_value=httpx.Response(200, json=[{"user_id": A, "bio": '{"connect_active": true}'}]))
    respx.get(f"{d.REST}/notifications").mock(return_value=PRE_079)
    respx.post(f"{d.REST}/rpc/deliver_introductions").mock(return_value=httpx.Response(404, json={"code": "PGRST202"}))
    out = await d.run_intro_delivery()
    assert out["delivered_members"] == 0 and pushes == []


def test_runs_hourly_by_default():
    assert d.DEFAULT_CRON == "0 * * * *"


def test_schedule_respects_flag(monkeypatch):
    class S:
        jobs = []

        def add_job(self, *a, **k):
            self.jobs.append(k["id"])

    monkeypatch.setenv("ENABLE_INTRO_DELIVERY", "false")
    assert d.schedule(S()) is False
    monkeypatch.setenv("ENABLE_INTRO_DELIVERY", "true")
    s = S()
    assert d.schedule(s) is True and s.jobs == ["intro_delivery"]
