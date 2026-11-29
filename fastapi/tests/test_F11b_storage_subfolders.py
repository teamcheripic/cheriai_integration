"""
F11b · Member images in sub-folders are deleted.

Live bug 2026-11-29: Storage's list endpoint returns one folder level, so
kyc/<uid>/draft/… (the KYC ID photo) and avatars/<uid>/blur/… (blurred
photos) survived account deletion and "Delete all members". Also covers the
orphan sweep that clears folders left behind by earlier deletions.
Supabase is respx-mocked; no network.
"""

import json
import os

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "service-test-key")
os.environ.setdefault("SUPABASE_ANON_KEY", "anon-test-key")
os.environ.setdefault("OPENAI_API_KEY", "test-openai-key")

import httpx
import respx

import admin_wipe
import member_actions as ma

BASE = ma.SUPABASE_URL
U = "11111111-1111-1111-1111-111111111111"
GONE = "22222222-2222-2222-2222-222222222222"
KEEP = "33333333-3333-3333-3333-333333333333"

# Bucket → {folder prefix → entries}. A folder entry has no "id".
TREE = {
    "avatars": {
        "": [{"name": GONE, "id": None}, {"name": KEEP, "id": None}, {"name": "public-assets", "id": None}],
        f"{U}/": [{"name": "primary-1.jpg", "id": "a"}, {"name": "blur", "id": None}],
        f"{U}/blur/": [{"name": "primary-1.jpg", "id": "b"}],
        f"{GONE}/": [{"name": "blur", "id": None}],
        f"{GONE}/blur/": [{"name": "old.jpg", "id": "c"}],
    },
    "media": {"": [], f"{U}/": []},
    "kyc": {
        "": [{"name": GONE, "id": None}],
        f"{U}/": [{"name": "kyc-face-1.jpg", "id": "d"}, {"name": "draft", "id": None}],
        f"{U}/draft/": [{"name": "kyc-id-1.jpg", "id": "e"}, {"name": "kyc-id-back-1.jpg", "id": "f"}],
        f"{GONE}/": [{"name": "draft", "id": None}],
        f"{GONE}/draft/": [{"name": "kyc-id-9.jpg", "id": "g"}],
    },
}


def mock_storage(removed):
    for bucket, tree in TREE.items():
        def lister(request, tree=tree):
            return httpx.Response(200, json=tree.get(json.loads(request.content)["prefix"], []))

        def remover(request, bucket=bucket):
            removed.extend(f"{bucket}/{p}" for p in json.loads(request.content)["prefixes"])
            return httpx.Response(200, json=[])

        respx.post(f"{BASE}/storage/v1/object/list/{bucket}").mock(side_effect=lister)
        respx.delete(f"{BASE}/storage/v1/object/{bucket}").mock(side_effect=remover)


@respx.mock
async def test_delete_storage_removes_files_in_sub_folders():
    removed = []
    mock_storage(removed)
    async with httpx.AsyncClient() as c:
        n = await ma._delete_storage(c, U)
    assert set(removed) == {
        f"avatars/{U}/primary-1.jpg",
        f"avatars/{U}/blur/primary-1.jpg",
        f"kyc/{U}/kyc-face-1.jpg",
        f"kyc/{U}/draft/kyc-id-1.jpg",
        f"kyc/{U}/draft/kyc-id-back-1.jpg",
    }
    assert n == 5
    # Folder names themselves are never sent as files.
    assert f"kyc/{U}/draft" not in removed and f"avatars/{U}/blur" not in removed


@respx.mock
async def test_orphan_sweep_only_removes_folders_of_deleted_logins():
    removed = []
    mock_storage(removed)
    respx.get(f"{admin_wipe.SUPABASE_URL}/auth/v1/admin/users").mock(
        return_value=httpx.Response(200, json={"users": [{"id": KEEP}, {"id": U}]}))
    n = await admin_wipe.sweep_orphan_storage()
    assert set(removed) == {f"avatars/{GONE}/blur/old.jpg", f"kyc/{GONE}/draft/kyc-id-9.jpg"}
    assert n == 2  # KEEP (still a login) and non-member folders untouched


@respx.mock
async def test_orphan_sweep_never_runs_blind():
    removed = []
    mock_storage(removed)
    respx.get(f"{admin_wipe.SUPABASE_URL}/auth/v1/admin/users").mock(return_value=httpx.Response(200, json={"users": []}))
    assert await admin_wipe.sweep_orphan_storage() == 0
    assert removed == []
