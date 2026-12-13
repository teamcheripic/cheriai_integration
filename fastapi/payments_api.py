"""
Payment-provider endpoints (documents/08_PAYMENT_PROVIDERS.md).

Member
  GET  /billing/config               active provider + how to pay (never cached by clients)
  POST /billing/checkout             { tier, platform, prefer?, success_url?, cancel_url?,
                                       agreement?: {accepted, terms_version, subscription_terms_version} }
  POST /billing/portal               { return_url? } → member's OWN provider
  POST /billing/app-store/sync       re-read the member from RevenueCat after an
                                     in-app purchase / restore (store billing)
Provider
  POST /billing/webhook/{provider}   signature-verified per provider
Admin
  GET  /admin/payments/providers
  PUT  /admin/payments/providers/{id}
  POST /admin/payments/active        { provider, reason }

Contract errors use one envelope:
  {"detail": {"code": "<code>", "message": "<member-safe text>", "errors"?: [...]}}

Checkout gates (compliance contract "Purchases", in order): age ≥
min_member_age (under_minimum_age), standing not terminated
(account_terminated), country_allows(country,'subscriptions')
(country_unavailable), agreement (agreement_required), no active paid
membership of the same or a higher tier (409 already_subscribed; a Lite →
Premium upgrade is sent to the member's billing portal, never a second
subscription). A purchase_agreements row is then recorded and the agreement
versions go into the Stripe metadata.

Agreement and the live PWA: the PWA never calls these routes (it uses Stripe
Payment Links), but older clients might. The agreement is REQUIRED when the
body carries an `agreement` key or the request sends
`X-CheriPic-Client: mobile`. Otherwise the checkout is allowed and recorded
with terms_version='implicit-legacy' (and logged).

Rate limits use the shared `rate_limit()` dependency (not @limiter.limit —
that breaks body parsing with postponed annotations).
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, NoReturn, Optional, Union

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

import compliance
from auth import get_current_admin_id, get_current_user_id, get_member_user_id
from payments import registry
from payments.base import (
    CHECKOUT_MODES,
    PAID_TIERS,
    PLATFORMS,
    PURCHASABLE_TIERS,
    BillingUser,
    NoSubscription,
    Provider,
    ProviderError,
    ProviderSettings,
    WebhookVerificationError,
    is_purchasable,
)
from payments.urls import default_return_urls, safe_return_url
from ratelimit import rate_limit

logger = logging.getLogger(__name__)

router = APIRouter()

KNOWN_TIERS = ("basic", "premium-lite", "premium")

MSG_UNAVAILABLE = "Payments are temporarily unavailable. Your membership isn't affected."
MSG_NOT_PURCHASABLE = "This plan isn't available to buy yet."
MSG_NO_SUBSCRIPTION = "You don't have a paid subscription to manage."


def _err(status: int, code: str, message: str, errors: Optional[List[str]] = None) -> NoReturn:
    detail: Dict[str, Any] = {"code": code, "message": message}
    if errors:
        detail["errors"] = errors
    raise HTTPException(status_code=status, detail=detail)


def _unavailable() -> NoReturn:
    _err(503, "provider_unavailable", MSG_UNAVAILABLE)


def _https(url: Optional[str]) -> bool:
    return isinstance(url, str) and url.lower().startswith("https://")


def _ready_for_sale(p: Provider) -> bool:
    return all(p.price_ready(t) for t in PURCHASABLE_TIERS)


def _tiers_block() -> Dict[str, Dict[str, bool]]:
    return {t: {"purchasable": is_purchasable(t)} for t in KNOWN_TIERS}


# =============================================================================
# Member endpoints
# =============================================================================
@router.get("/billing/config", tags=["Billing"], dependencies=[Depends(rate_limit("billing_config"))])
async def billing_config(platform: str = "web", user_id: str = Depends(get_member_user_id)):
    # ios/android → the store provider only (store rules); web → admin's active.
    res = await registry.resolve_for_platform(platform if platform in PLATFORMS else "web")
    p = res.provider
    if p is None or not _ready_for_sale(p):
        if p is not None:
            logger.warning("[payments] active provider %s has no price for a purchasable tier", p.id)
        return {
            "provider": None,
            "display_name": None,
            "mode": None,
            "publishable_key": None,
            "available": False,
            "message": MSG_UNAVAILABLE,
            "failover": False,
            "tiers": _tiers_block(),
        }
    tiers = _tiers_block()
    if p.id == registry.STORE_PROVIDER_ID:
        # The app shows the store's own localized price for these products.
        for t, block in tiers.items():
            product = p.product_for(t, platform)  # type: ignore[attr-defined]
            if product and block["purchasable"]:
                block["product_id"] = product  # type: ignore[assignment]
    return {
        "provider": p.id,
        "display_name": p.settings.display_name,
        "mode": p.settings.checkout_mode,  # hosted_redirect | payment_link | sdk
        "publishable_key": p.settings.publishable_key,
        "available": True,
        "message": None,
        "failover": res.failover,
        "tiers": tiers,
    }


class Agreement(BaseModel):
    accepted: bool = False
    terms_version: Optional[str] = None
    subscription_terms_version: Optional[str] = None


class CheckoutBody(BaseModel):
    tier: str
    platform: str = "web"
    prefer: Optional[str] = None  # "redirect" → hosted page even for sdk-mode providers
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None
    agreement: Optional[Agreement] = None


IMPLICIT_LEGACY_TERMS = "implicit-legacy"
MOBILE_CLIENT_HEADER = "x-cheripic-client"

MSG_UNDER_AGE = "You must be {age} or older to buy a membership."
MSG_AGE_UNKNOWN = "We couldn't confirm your age. Please contact support@cheripic.com."
MSG_TERMINATED = "This account has been closed, so it can't buy a membership."
MSG_COUNTRY = "Memberships aren't available in your country yet."
MSG_AGREEMENT = "Please accept the Terms and the subscription terms to continue."
MSG_ALREADY = "You already have this membership (or a higher one). Manage it in Manage subscription."
# Native apps never link to another payment system (store anti-steering rules).
MSG_MANAGED_ELSEWHERE = (
    "Your membership was bought on the CheriPic website, so it's managed there. "
    "Sign in to CheriPic in a web browser to change or cancel it."
)


def is_native_client(request: Optional[Request], platform: Optional[str] = None) -> bool:
    if platform in registry.NATIVE_PLATFORMS:
        return True
    hdr = (request.headers.get(MOBILE_CLIENT_HEADER) if request is not None else None) or ""
    return hdr.strip().lower() == "mobile"


class CheckoutGateError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


def agreement_required_for(request: Optional[Request], agreement_key_present: bool) -> bool:
    """Agreement is mandatory when the client sent the key or declares itself
    a mobile client; legacy callers (no key, no header) get implicit-legacy."""
    if agreement_key_present:
        return True
    hdr = (request.headers.get(MOBILE_CLIENT_HEADER) if request is not None else None) or ""
    return hdr.strip().lower() == "mobile"


async def run_checkout_gates(
    user_id: str,
    tier: str,
    *,
    agreement: Optional[Agreement],
    agreement_required: bool,
) -> Dict[str, Any]:
    """Compliance gates 1–5 in contract order. Raises CheckoutGateError.
    Returns {"agreement": {...versions...}, "existing": row|None,
    "upgrade": bool}; `upgrade` means Lite → Premium (caller must NOT create
    a second subscription)."""
    # 1. Profile + minimum age.
    profile = await compliance.fetch_profile_basics(user_id)
    min_age = await compliance.min_member_age()
    age = compliance.age_from_dob((profile or {}).get("date_of_birth"))
    if profile is None or age is None:
        raise CheckoutGateError(403, "under_minimum_age", MSG_AGE_UNKNOWN)
    if age < min_age:
        raise CheckoutGateError(403, "under_minimum_age", MSG_UNDER_AGE.format(age=min_age))
    # 2. Standing.
    if await compliance.member_standing(user_id) == "terminated":
        raise CheckoutGateError(403, "account_terminated", MSG_TERMINATED)
    # 3. Country.
    if not await compliance.country_allows(profile.get("country_of_residence"), "subscriptions"):
        raise CheckoutGateError(403, "country_unavailable", MSG_COUNTRY)
    # 4. Agreement.
    if agreement_required:
        if (
            agreement is None
            or agreement.accepted is not True
            or not (agreement.terms_version or "").strip()
            or not (agreement.subscription_terms_version or "").strip()
        ):
            raise CheckoutGateError(422, "agreement_required", MSG_AGREEMENT)
        versions = {
            "terms_version": agreement.terms_version.strip()[:40],  # type: ignore[union-attr]
            "subscription_terms_version": agreement.subscription_terms_version.strip()[:40],  # type: ignore[union-attr]
        }
    else:
        logger.info("[payments] checkout without agreement from a legacy client; recording implicit-legacy")
        versions = {"terms_version": IMPLICIT_LEGACY_TERMS, "subscription_terms_version": IMPLICIT_LEGACY_TERMS}
    # 5. Duplicate / upgrade.
    existing = await compliance.active_paid_membership(user_id)
    upgrade = False
    if existing:
        have = compliance.TIER_RANK.get(existing.get("tier") or "basic", 0)
        want = compliance.TIER_RANK.get(tier, 0)
        if have >= want:
            raise CheckoutGateError(409, "already_subscribed", MSG_ALREADY)
        upgrade = True
    return {"agreement": versions, "existing": existing, "upgrade": upgrade}


async def record_agreement(
    user_id: str, tier: str, versions: Dict[str, str], *, provider: str, checkout_ref: Optional[str]
) -> Optional[str]:
    price = await compliance.tier_price(tier)
    return await compliance.record_purchase_agreement({
        "user_id": user_id,
        "tier": tier,
        "price": price.get("price"),
        "currency": price.get("currency"),
        "billing_interval": price.get("billing_interval"),
        "terms_version": versions.get("terms_version"),
        "subscription_terms_version": versions.get("subscription_terms_version"),
        "channel": "app_store" if provider == "app_store" else "web",
        "provider": provider,
        "checkout_ref": checkout_ref,
    })


def _checkout_ref(result: Any) -> Optional[str]:
    params = getattr(result, "params", None) or {}
    if params.get("subscription_id"):
        return str(params["subscription_id"])
    m = re.search(r"(cs_(?:test|live)_[A-Za-z0-9]+)", getattr(result, "url", None) or "")
    return m.group(1) if m else None


@router.post("/billing/checkout", tags=["Billing"], dependencies=[Depends(rate_limit("billing_checkout"))])
async def billing_checkout(body: CheckoutBody, request: Request, user_id: str = Depends(get_current_user_id)):
    if body.tier not in KNOWN_TIERS:
        _err(422, "invalid_tier", "Unknown plan.")
    if not is_purchasable(body.tier):
        _err(409, "tier_not_purchasable", MSG_NOT_PURCHASABLE)
    platform = body.platform if body.platform in PLATFORMS else "web"
    prefer = "redirect" if body.prefer == "redirect" else None

    try:
        gate = await run_checkout_gates(
            user_id, body.tier, agreement=body.agreement,
            agreement_required=agreement_required_for(request, "agreement" in body.model_fields_set),
        )
    except CheckoutGateError as g:
        _err(g.status, g.code, g.message)

    d_success, d_cancel = default_return_urls(platform)
    success_url = safe_return_url(body.success_url, "/#/profile?checkout=success") if body.success_url else d_success
    cancel_url = safe_return_url(body.cancel_url, "/#/pricing") if body.cancel_url else d_cancel

    native = platform in registry.NATIVE_PLATFORMS
    existing_provider = (gate["existing"] or {}).get("payment_provider") or "stripe"
    if gate["upgrade"] and native and existing_provider != registry.STORE_PROVIDER_ID:
        # Paid on the web: the app may not link out to that billing system.
        _err(409, "managed_elsewhere", MSG_MANAGED_ELSEWHERE)
    if gate["upgrade"] and not (native and existing_provider == registry.STORE_PROVIDER_ID):
        # Lite → Premium: change the EXISTING subscription in the member's
        # own billing portal (proration handled there) — never a second one.
        # (A store subscriber upgrading in the app buys the higher product in
        # the same subscription group; the store prorates — falls through.)
        try:
            url = await open_portal(user_id, success_url)
        except Exception as e:
            logger.warning("[payments] upgrade portal unavailable: %s", type(e).__name__)
            _err(409, "already_subscribed", "You already have a membership. Change your plan in Manage subscription.")
        if not _https(url):
            _err(409, "already_subscribed", "You already have a membership. Change your plan in Manage subscription.")
        provider_id = (gate["existing"] or {}).get("payment_provider") or "stripe"
        await record_agreement(user_id, body.tier, gate["agreement"], provider=provider_id, checkout_ref="upgrade_portal")
        return {"provider": provider_id, "mode": "redirect", "url": url, "upgrade": "portal"}

    res = await registry.resolve_for_platform(platform)
    p = res.provider
    if p is None:
        _unavailable()

    metadata = {
        "terms_version": gate["agreement"]["terms_version"],
        "subscription_terms_version": gate["agreement"]["subscription_terms_version"],
    }
    try:
        result = await p.create_checkout(
            BillingUser(id=user_id, metadata=metadata), body.tier, platform,
            success_url=success_url, cancel_url=cancel_url, prefer=prefer,
        )
    except ProviderError as e:
        logger.warning("[payments] checkout via %s unavailable: %s (%s)", p.id, type(e).__name__, e)
        _unavailable()
    except Exception as e:
        logger.error("[payments] checkout via %s failed: %r", p.id, e, exc_info=True)
        _unavailable()

    if result.mode == "redirect":
        if not _https(result.url):
            logger.error("[payments] %s returned a non-https checkout url", p.id)
            _unavailable()
    elif prefer == "redirect" or result.mode != "sdk":
        _unavailable()
    await record_agreement(user_id, body.tier, gate["agreement"], provider=p.id, checkout_ref=_checkout_ref(result))
    return result.to_response(p.id)


class PortalBody(BaseModel):
    return_url: Optional[str] = None
    platform: Optional[str] = None


class ManagedElsewhere(ProviderError):
    """Native client, member billed by a web gateway: no link may be shown."""

    code = "managed_elsewhere"


async def open_portal(user_id: str, return_url: Optional[str], *, native: bool = False) -> str:
    """Member's OWN provider portal URL. Raises NoSubscription /
    ManagedElsewhere / ProviderError. Used by /billing/portal and the legacy
    /billing/portal-session."""
    m = await registry.get_member_billing(user_id)
    if m is None or not m.customer_id:
        raise NoSubscription("no customer on file")
    if native and m.payment_provider != registry.STORE_PROVIDER_ID:
        raise ManagedElsewhere(m.payment_provider)
    p = await registry.get_provider(m.payment_provider)
    if p is None:
        raise ProviderError(f"unknown provider {m.payment_provider}")
    return await p.create_portal(BillingUser(id=user_id), m, return_url=safe_return_url(return_url))


# Not standing-gated: a terminated member must still be able to cancel.
@router.post("/billing/portal", tags=["Billing"], dependencies=[Depends(rate_limit("billing_checkout"))])
async def billing_portal(request: Request, body: Optional[PortalBody] = None, user_id: str = Depends(get_current_user_id)):
    native = is_native_client(request, body.platform if body else None)
    try:
        url = await open_portal(user_id, body.return_url if body else None, native=native)
    except NoSubscription:
        _err(404, "no_subscription", MSG_NO_SUBSCRIPTION)
    except ManagedElsewhere:
        _err(409, "managed_elsewhere", MSG_MANAGED_ELSEWHERE)
    except ProviderError as e:
        logger.warning("[payments] portal unavailable: %s (%s)", type(e).__name__, e)
        _unavailable()
    except Exception as e:
        logger.error("[payments] portal failed: %r", e, exc_info=True)
        _unavailable()
    if not _https(url):
        _unavailable()
    return {"url": url}


async def legacy_checkout_session(
    user_id: str, price_id: str, success_url: str, cancel_url: str, metadata: Optional[Dict[str, str]] = None
) -> str:
    """/billing/create-checkout-session (contract unchanged: Stripe price id
    in, redirect url out). Stripe active → the original Checkout Session
    path; another provider active → the tier behind that price via the
    active provider's hosted page."""
    import billing

    res = await registry.resolve_active(exclude=(registry.STORE_PROVIDER_ID,))
    p = res.provider
    if p is None or p.id == "stripe":
        return await billing.create_checkout_session(
            user_id=user_id, price_id=price_id, success_url=success_url, cancel_url=cancel_url,
            extra_metadata=metadata,
        )
    await billing.refresh_price_to_tier_from_db()
    tier = billing._tier_for_price(price_id)
    if not tier or not is_purchasable(tier):
        raise ValueError("price_id is not a purchasable plan")
    result = await p.create_checkout(
        BillingUser(id=user_id, metadata=dict(metadata or {})), tier, "web",
        success_url=success_url, cancel_url=cancel_url, prefer="redirect",
    )
    if result.mode != "redirect" or not _https(result.url):
        raise ProviderError("active provider has no hosted checkout")
    return result.url or ""


# Not standing-gated: restoring what the member already paid the store for
# must always work. The state comes from RevenueCat, never from the client.
@router.post("/billing/app-store/sync", tags=["Billing"], dependencies=[Depends(rate_limit("billing_checkout"))])
async def billing_app_store_sync(user_id: str = Depends(get_current_user_id)):
    p = await registry.get_provider(registry.STORE_PROVIDER_ID)
    if p is None or not p.implemented or not p.is_configured():
        _unavailable()
    from payments.app_store import log_store_event

    try:
        out = await p.sync_member(user_id)  # type: ignore[attr-defined]
    except ProviderError as e:
        logger.warning("[payments] app_store sync unavailable: %s", e)
        await log_store_event(source="app_sync", event_type="SYNC", outcome="error", user_id=user_id, detail=str(e))
        _unavailable()
    except Exception as e:
        logger.error("[payments] app_store sync failed: %r", e, exc_info=True)
        await log_store_event(source="app_sync", event_type="SYNC", outcome="error", user_id=user_id, detail=type(e).__name__)
        _unavailable()
    await log_store_event(
        source="app_sync", event_type="SYNC", user_id=user_id,
        outcome="applied" if out.get("applied") else "unchanged", tier=out.get("tier"),
        detail=out.get("reason"),
    )
    return {"tier": out.get("tier") or "basic", "applied": bool(out.get("applied"))}


# =============================================================================
# Webhooks
# =============================================================================
@router.post("/billing/webhook/{provider}", tags=["Billing"])
async def billing_webhook(provider: str, request: Request):
    if registry.provider_class(provider) is None:
        _err(404, "unknown_provider", "Unknown payment provider.")
    p = await registry.get_provider(provider)
    if p is None:
        _err(404, "unknown_provider", "Unknown payment provider.")
    if not p.implemented:
        _err(501, "provider_not_implemented", "This provider isn't supported yet.")
    body = await request.body()
    try:
        return await p.handle_webhook(request.headers, body)
    except WebhookVerificationError as e:
        logger.warning("[payments] %s webhook rejected: %s", provider, e)
        _err(400, "invalid_signature", "Invalid signature.")
    except Exception as e:
        # Idempotency claim already released → non-2xx makes the provider retry.
        logger.error("[payments] %s webhook error: %r", provider, e, exc_info=True)
        _err(500, "webhook_processing_failed", "Webhook processing failed.")


# =============================================================================
# Admin
# =============================================================================
_PG = registry.PG_BASE
_HEADERS = registry._HEADERS
_SECRET_RE = re.compile(r"^(sk|rk)_|^whsec_", re.IGNORECASE)
_actor_cache: Dict[str, tuple] = {}


def _provider_out(p: Provider, counts: Dict[str, int]) -> Dict[str, Any]:
    s = p.settings
    return {
        "id": s.id,
        "display_name": s.display_name,
        "enabled": s.enabled,
        "is_active": s.is_active,
        "checkout_mode": s.checkout_mode,
        "publishable_key": s.publishable_key,
        "config": s.config or {},
        "priority": s.priority,
        "secret_configured": p.is_configured(),
        "webhook_secret_configured": p.webhook_configured(),
        "implemented": p.implemented,
        "unusable_reason": registry.unusable_reason(p),
        "updated_at": s.updated_at,
        "updated_by": s.updated_by,
        "subscriber_count": counts.get(s.id, 0),
        "prices": [
            {k: v for k, v in pr.to_dict().items()}
            for pr in sorted(s.prices.values(), key=lambda x: PAID_TIERS.index(x.tier) if x.tier in PAID_TIERS else 99)
        ],
    }


async def _actor_email(client: httpx.AsyncClient, uid: Optional[str]) -> Optional[str]:
    if not uid:
        return None
    hit = _actor_cache.get(uid)
    if hit and time.monotonic() - hit[1] < 600:
        return hit[0]
    email = None
    try:
        r = await client.get(f"{registry.SUPABASE_URL}/auth/v1/admin/users/{uid}", headers=_HEADERS)
        if r.status_code < 300:
            email = (r.json() or {}).get("email")
    except Exception:
        email = None
    _actor_cache[uid] = (email, time.monotonic())
    return email


async def _events(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    try:
        r = await client.get(
            f"{_PG}/payment_provider_events",
            params={"select": "id,from_provider,to_provider,changed_by,reason,created_at",
                    "order": "created_at.desc", "limit": "50"},
            headers=_HEADERS,
        )
        if r.status_code >= 300:
            return []
        rows = r.json() or []
    except Exception:
        return []
    out = []
    for e in rows:
        out.append({
            "id": e.get("id"),
            "from_provider": e.get("from_provider"),
            "to_provider": e.get("to_provider"),
            "reason": e.get("reason"),
            "created_at": e.get("created_at"),
            "changed_by": e.get("changed_by"),
            "actor_email": await _actor_email(client, e.get("changed_by")),
        })
    return out


async def _subscriber_counts(client: httpx.AsyncClient) -> Dict[str, int]:
    """Active paid memberships per provider (they stay on their provider)."""
    params = {"select": "payment_provider", "is_active": "eq.true", "tier": "neq.basic"}
    try:
        r = await client.get(f"{_PG}/user_memberships", params=params, headers=_HEADERS)
        if r.status_code == 400:  # pre-054: no payment_provider column → all Stripe
            r = await client.get(f"{_PG}/user_memberships",
                                 params={"select": "tier", "is_active": "eq.true", "tier": "neq.basic"},
                                 headers=_HEADERS)
        if r.status_code >= 300:
            return {}
        counts: Dict[str, int] = {}
        for row in r.json() or []:
            pid = row.get("payment_provider") or "stripe"
            counts[pid] = counts.get(pid, 0) + 1
        return counts
    except Exception:
        return {}


@router.get("/admin/payments/providers", tags=["Admin"], dependencies=[Depends(rate_limit("admin_payments"))])
async def admin_list_providers(admin_id: str = Depends(get_current_admin_id)):
    snap = await registry.load_snapshot(force=True)
    res = await registry.resolve_active()
    async with httpx.AsyncClient(timeout=10.0) as client:
        counts = await _subscriber_counts(client)
        events = await _events(client) if snap.source == "db" else []
    return {
        "providers": [_provider_out(registry.build(s), counts) for s in snap.providers],
        "events": events,
        "subscriber_counts": counts,
        "payments_auto_failover": await registry.auto_failover_enabled(),
        "resolved_provider": res.provider.id if res.provider else None,
        "failover": res.failover,
        "source": snap.source,  # "fallback" = migration 054 not applied (read-only)
    }


class PriceIn(BaseModel):
    tier: str
    price_ref: Optional[str] = None
    payment_link: Optional[str] = None
    amount: Optional[float] = None
    currency: Optional[str] = None
    active: bool = True


class ProviderUpdate(BaseModel):
    enabled: Optional[bool] = None
    checkout_mode: Optional[str] = None
    publishable_key: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    priority: Optional[int] = None
    display_name: Optional[str] = None
    prices: Optional[Union[List[PriceIn], Dict[str, Dict[str, Any]]]] = None


def _norm_prices(raw: Any) -> List[PriceIn]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [PriceIn(tier=t, **{k: v for k, v in (v or {}).items() if k != "tier"}) for t, v in raw.items()]
    return list(raw)


def _looks_secret(v: Any) -> bool:
    return isinstance(v, str) and bool(_SECRET_RE.match(v.strip()))


def _config_has_secret(obj: Any) -> bool:
    if isinstance(obj, dict):
        return any(_config_has_secret(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_config_has_secret(v) for v in obj)
    return _looks_secret(obj)


def _tables_missing() -> NoReturn:
    _err(503, "payments_tables_missing",
         "Payment provider settings need migration 054_payment_providers.sql to be applied.")


@router.put("/admin/payments/providers/{provider_id}", tags=["Admin"], dependencies=[Depends(rate_limit("admin_payments"))])
async def admin_update_provider(provider_id: str, body: ProviderUpdate, admin_id: str = Depends(get_current_admin_id)):
    snap = await registry.load_snapshot(force=True)
    if snap.source != "db":
        _tables_missing()
    current = snap.get(provider_id)
    if current is None:
        _err(404, "provider_not_found", "Unknown payment provider.")

    fields = body.model_fields_set
    errors: List[str] = []
    secret = False
    patch: Dict[str, Any] = {}

    if "enabled" in fields and body.enabled is not None:
        if body.enabled is False and current.is_active:
            _err(409, "cannot_disable_active", "Make another provider active before disabling this one.",
                 ["This provider is active. Switch the active provider first."])
        patch["enabled"] = body.enabled
    if "checkout_mode" in fields and body.checkout_mode is not None:
        if body.checkout_mode not in CHECKOUT_MODES:
            errors.append(f"checkout_mode must be one of {', '.join(CHECKOUT_MODES)}.")
        patch["checkout_mode"] = body.checkout_mode
    if "publishable_key" in fields:
        key = (body.publishable_key or "").strip() or None
        if key and _looks_secret(key):
            secret = True
            errors.append("That looks like a SECRET key. Only publishable keys belong here; secrets go in the backend environment.")
        patch["publishable_key"] = key
    if "config" in fields and body.config is not None:
        if _config_has_secret(body.config):
            secret = True
            errors.append("Config contains a value that looks like a secret key.")
        patch["config"] = body.config
    if "priority" in fields and body.priority is not None:
        if not 0 <= body.priority <= 1000:
            errors.append("priority must be between 0 and 1000.")
        patch["priority"] = body.priority
    if "display_name" in fields and body.display_name:
        patch["display_name"] = body.display_name.strip()[:80]

    price_rows: List[Dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat()
    for pr in _norm_prices(body.prices if "prices" in fields else None):
        if pr.tier not in PAID_TIERS:
            errors.append(f"Unknown tier '{pr.tier}'.")
            continue
        link = (pr.payment_link or "").strip() or None
        ref = (pr.price_ref or "").strip() or None
        cur = (pr.currency or "").strip().lower() or (current.config or {}).get("currency") or "usd"
        if link and not link.lower().startswith("https://"):
            errors.append(f"{pr.tier}: payment link must start with https://")
        if not re.fullmatch(r"[a-z]{3}", cur):
            errors.append(f"{pr.tier}: currency must be a 3-letter ISO code.")
        if pr.amount is not None and pr.amount < 0:
            errors.append(f"{pr.tier}: amount must be non-negative.")
        if _looks_secret(ref):
            secret = True
            errors.append(f"{pr.tier}: price reference looks like a secret key.")
        price_rows.append({
            "provider_id": provider_id, "tier": pr.tier, "price_ref": ref, "payment_link": link,
            "currency": cur, "amount": pr.amount, "active": pr.active, "updated_at": now,
        })

    if errors:
        if secret:
            _err(422, "secret_not_allowed", "Secret keys can't be stored in provider settings.", errors)
        _err(422, "invalid_settings", "Some provider settings are invalid.", errors)

    async with httpx.AsyncClient(timeout=10.0) as client:
        if patch:
            patch.update({"updated_at": now, "updated_by": admin_id})
            r = await client.patch(f"{_PG}/payment_providers", params={"id": f"eq.{provider_id}"},
                                   json=patch, headers={**_HEADERS, "Prefer": "return=minimal"})
            if r.status_code >= 300:
                logger.error("[payments] provider update failed [%s]: %s", r.status_code, r.text[:300])
                _err(502, "update_failed", "Could not save provider settings.")
        if price_rows:
            r = await client.post(
                f"{_PG}/payment_provider_prices", params={"on_conflict": "provider_id,tier"}, json=price_rows,
                headers={**_HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"},
            )
            if r.status_code >= 300:
                logger.error("[payments] price upsert failed [%s]: %s", r.status_code, r.text[:300])
                _err(502, "update_failed", "Could not save provider prices.")

    registry.invalidate_cache()
    snap = await registry.load_snapshot(force=True)
    updated = snap.get(provider_id) or current
    async with httpx.AsyncClient(timeout=10.0) as client:
        counts = await _subscriber_counts(client)
    return {"provider": _provider_out(registry.build(updated), counts)}


class SwitchBody(BaseModel):
    provider: str
    reason: str = ""


def switch_refusals(p: Provider) -> List[tuple]:
    """[(code, message)] reasons `p` can't become active."""
    out = []
    if p.id == registry.STORE_PROVIDER_ID:
        out.append(("store_provider_native_only",
                    "App Store / Google Play sells inside the iOS and Android apps only. Enable it for the apps; "
                    "it can't be the website's active provider."))
    if not p.settings.enabled:
        out.append(("provider_disabled", "The provider is disabled. Enable it first."))
    if not p.implemented:
        out.append(("provider_not_implemented", "This provider's integration isn't built yet."))
    if not p.is_configured():
        envs = ", ".join(p.secret_env) or "secret"
        out.append(("secret_missing", f"Its secret key ({envs}) is not configured in the backend environment."))
    missing = [t for t in PURCHASABLE_TIERS if not p.price_ready(t)]
    if missing:
        out.append(("prices_missing",
                    f"Missing {p.settings.checkout_mode} price for: {', '.join(missing)}."))
    return out


async def _switch(client: httpx.AsyncClient, target: str, previous: Optional[str], admin_id: str, reason: str) -> bool:
    r = await client.post(f"{_PG}/rpc/set_active_payment_provider",
                          json={"p_provider": target, "p_admin": admin_id, "p_reason": reason}, headers=_HEADERS)
    if r.status_code < 300:
        data = r.json() if r.content else {}
        return bool((data or {}).get("changed", True))
    code = None
    try:
        code = (r.json() or {}).get("code")
    except Exception:
        pass
    if not (r.status_code == 404 or code == "PGRST202"):
        logger.error("[payments] set_active_payment_provider failed [%s]: %s", r.status_code, r.text[:300])
        _err(502, "switch_failed", "Could not switch the active provider.")

    # RPC not deployed: two-step flip (partial unique index needs off → on).
    now = datetime.now(timezone.utc).isoformat()
    h = {**_HEADERS, "Prefer": "return=minimal"}
    r1 = await client.patch(f"{_PG}/payment_providers", params={"is_active": "eq.true"},
                            json={"is_active": False, "updated_at": now, "updated_by": admin_id}, headers=h)
    r2 = await client.patch(f"{_PG}/payment_providers", params={"id": f"eq.{target}"},
                            json={"is_active": True, "updated_at": now, "updated_by": admin_id}, headers=h)
    if r1.status_code >= 300 or r2.status_code >= 300:
        if previous:
            await client.patch(f"{_PG}/payment_providers", params={"id": f"eq.{previous}"},
                               json={"is_active": True}, headers=h)
        _err(502, "switch_failed", "Could not switch the active provider.")
    await client.post(f"{_PG}/payment_provider_events",
                      json={"from_provider": previous, "to_provider": target, "changed_by": admin_id, "reason": reason},
                      headers=h)
    return True


@router.post("/admin/payments/active", tags=["Admin"], dependencies=[Depends(rate_limit("admin_payments"))])
async def admin_set_active(body: SwitchBody, admin_id: str = Depends(get_current_admin_id)):
    reason = (body.reason or "").strip()
    if len(reason) < 3:
        _err(422, "reason_required", "Give a reason for the switch.", ["A reason (at least 3 characters) is required."])
    snap = await registry.load_snapshot(force=True)
    if snap.source != "db":
        _tables_missing()
    target = snap.get(body.provider)
    if target is None:
        _err(404, "provider_not_found", "Unknown payment provider.")
    previous = next((s.id for s in snap.providers if s.is_active), None)
    if previous == target.id:
        return {"changed": False, "active": target.id, "from": previous, "to": target.id}

    refusals = switch_refusals(registry.build(target))
    if refusals:
        _err(409, refusals[0][0], "This provider can't be made active yet.", [m for _, m in refusals])

    async with httpx.AsyncClient(timeout=10.0) as client:
        changed = await _switch(client, target.id, previous, admin_id, reason[:500])
    registry.invalidate_cache()
    logger.warning("[payments] active provider switched %s → %s by admin", previous, target.id)
    return {"changed": changed, "active": target.id, "from": previous, "to": target.id}


# Re-exported for main.py's legacy endpoints and tests.
__all__ = ["router", "open_portal", "legacy_checkout_session", "switch_refusals", "ProviderSettings"]
