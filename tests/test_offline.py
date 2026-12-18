"""Tests that need no database, no Supabase and no provider keys.

    python -m pytest -q
"""
import hashlib
import hmac
import json
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app import util
from app.config import get_settings
from app.main import app
from app.routers import auth as auth_router
from app.services import kora, payhero, paystack, profiles

client = TestClient(app)          # not used as a context manager, so no database pool opens


# --------------------------------------------------------------------- util --
@pytest.mark.parametrize("raw,want", [
    ("0712345678", "254712345678"), ("+254 712 345 678", "254712345678"),
    ("254112345678", "254112345678"), ("712345678", "254712345678"),
    ("0812345678", None), ("12345", None), ("", None),
])
def test_kenyan_numbers(raw, want):
    assert util.kenyan_msisdn(raw) == want


def test_phone_forms():
    assert util.local_phone("254712345678") == "0712345678"
    assert util.mask_phone("254712345412") == "+254 7•• ••• 412"


def test_kes_rounding_never_shortchanges():
    # deposits round the shillings up, payouts round them down
    assert util.kes_up(Decimal("2.00"), 129.5) == 259
    assert util.kes_up(Decimal("2.01"), 129.5) == 261       # 260.295 → 261
    assert util.kes_down(Decimal("5.00"), 129.5) == 647     # 647.5 → 647


def test_codes_avoid_lookalikes():
    for _ in range(200):
        c = util.referral_code()
        assert c.startswith("ORBIS-") and len(c) == 11
        assert not set(c[6:]) & set("01OIL")
    assert util.reference("DP").startswith("DP-")


def test_tron_address():
    assert util.TRON_ADDRESS.fullmatch("TQj1U9ni82vRkCoEkfxDCzfF9nFuedfGgn")
    assert not util.TRON_ADDRESS.fullmatch("0xabc")


# --------------------------------------------------------------------- kora --
def test_mpesa_defaults_to_kora():
    from app.config import Settings
    assert not Settings(_env_file=None).mpesa_uses_kora
    assert Settings(_env_file=None, mpesa_provider="kora").mpesa_uses_kora


@pytest.mark.parametrize("origin", ["https://zenytrade.com", "https://www.zenytrade.com"])
def test_zenytrade_price_preflight(origin):
    response = client.options("/prices/history?symbol=EUR%2FUSD&seconds=900", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    })
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


def test_kora_status_words():
    assert kora.status_says({"status": "success"}) == "success"
    assert kora.status_says({"status": "failed"}) == "failed"
    assert kora.status_says({"status": "processing"}) == "pending"


def test_kora_signature(monkeypatch):
    monkeypatch.setattr(get_settings(), "kora_secret_key", "sk_test_x")
    data = {"reference": "DP-1", "currency": "KES", "amount": 259, "status": "success"}
    sig = hmac.new(b"sk_test_x", json.dumps(data, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
    assert kora.signature_ok({"event": "charge.success", "data": data}, sig)
    assert not kora.signature_ok({"event": "charge.success", "data": data}, "0" * 64)
    assert client.post("/webhooks/kora", json={"data": data}, headers={"x-korapay-signature": "bad"}).status_code == 401


# ------------------------------------------------------------------ payhero --
def test_payhero_stk_callback():
    info = payhero.parse_callback({"status": True, "response": {
        "Amount": 259, "CheckoutRequestID": "ws_CO_1", "ExternalReference": "DP-ABC",
        "MpesaReceiptNumber": "SAE3YULR0Y", "ResultCode": 0, "ResultDesc": "ok", "Status": "Success"}})
    assert info["reference"] == "DP-ABC" and info["ok"] and not info["failed"]
    assert info["receipt"] == "SAE3YULR0Y" and info["amount"] == 259


def test_payhero_failed_callback():
    info = payhero.parse_callback({"status": False, "response": {
        "ExternalReference": "DP-ABC", "ResultCode": 1032, "ResultDesc": "Request cancelled by user",
        "Status": "Failed"}})
    assert not info["ok"] and info["failed"] and "cancelled" in info["reason"]


def test_payhero_status_words():
    assert payhero.status_says({"status": "SUCCESS"}) == "success"
    assert payhero.status_says({"status": "FAILED"}) == "failed"
    assert payhero.status_says({"status": "QUEUED"}) == "pending"


# ----------------------------------------------------------------- paystack --
def test_paystack_signature(monkeypatch):
    monkeypatch.setattr(get_settings(), "paystack_secret_key", "sk_test_x")
    body = b'{"event":"charge.success"}'
    good = hmac.new(b"sk_test_x", body, hashlib.sha512).hexdigest()
    assert paystack.signature_ok(body, good)
    assert not paystack.signature_ok(body, "0" * 128)
    assert not paystack.signature_ok(body, None)


# ---------------------------------------------------------------------- api --
def test_rates_reflect_the_rules():
    r = client.get("/rates").json()
    assert r["minDepositUsd"] == 2 and r["minWithdrawUsd"] == 5 and r["withdrawFeeUsd"] == 1


def test_signed_in_routes_need_a_token():
    for path in ("/me", "/accounts", "/payment-methods", "/referrals/link", "/transactions",
                 "/trades/open", "/trades/closed", "/trades/stats", "/reports/profit", "/confirmations",
                 "/preferences", "/sessions"):
        r = client.get(path)
        assert r.status_code == 401, path
        assert r.json()["detail"]


def test_validation_is_one_sentence():
    r = client.post("/auth/signup", json={"name": "A", "email": "nope", "password": "short"})
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], str)


def test_google_off_says_so(monkeypatch):
    async def off(provider):
        return False
    monkeypatch.setattr(auth_router.supabase_auth, "provider_enabled", off)
    r = client.get("/auth/google")
    assert r.status_code == 503 and "Google" in r.json()["detail"]


def test_google_url_points_back_to_login(monkeypatch):
    async def on(provider):
        return True
    monkeypatch.setattr(auth_router.supabase_auth, "provider_enabled", on)
    url = client.get("/auth/google", params={"ref": "orbis-abcde"}).json()["url"]
    assert "/auth/v1/authorize" in url and "provider=google" in url
    assert "ORBIS-ABCDE" in url


def test_payhero_webhook_needs_the_token(monkeypatch):
    monkeypatch.setattr(get_settings(), "payhero_callback_token", "secret-token")
    assert client.post("/webhooks/payhero?token=wrong", json={}).status_code == 403


def test_paystack_webhook_needs_a_signature(monkeypatch):
    monkeypatch.setattr(get_settings(), "paystack_secret_key", "sk_test_x")
    r = client.post("/webhooks/paystack", content=json.dumps({"event": "charge.success"}),
                    headers={"x-paystack-signature": "bad"})
    assert r.status_code == 401


# ------------------------------------------------ sign-up, Supabase mocked --
def test_signup_rejects_an_unknown_referral_code(monkeypatch):
    async def none(code, conn=None):
        return None
    monkeypatch.setattr(profiles, "referrer_id", none)
    r = client.post("/auth/signup", json={"name": "Ada", "email": "ada@example.com",
                                          "password": "longenough", "phone": "0712345678",
                                          "referral_code": "ORBIS-ZZZZZ"})
    assert r.status_code == 400 and "referral" in r.json()["detail"].lower()


def test_signup_with_email_confirmation(monkeypatch):
    made = {}

    async def fake_sign_up(email, password, data, redirect_to):
        return {"id": "u1", "email": email, "identities": [{"id": "i1"}]}

    async def fake_ensure(uid, email, name=None, ref=None, phone=None, provider=None):
        made.update(uid=uid, email=email, name=name, phone=phone)
        return {}

    monkeypatch.setattr(auth_router.supabase_auth, "sign_up", fake_sign_up)
    monkeypatch.setattr(profiles, "ensure", fake_ensure)
    r = client.post("/auth/signup", json={"name": "Ada", "email": "ada@example.com", "password": "longenough",
                                          "phone": "0712 345 678"})
    assert r.status_code == 200 and r.json() == {"confirm_email": True, "email": "ada@example.com"}
    assert made == {"uid": "u1", "email": "ada@example.com", "name": "Ada", "phone": "+254712345678"}


def test_signup_rejects_a_bad_phone():
    r = client.post("/auth/signup", json={"name": "Ada", "email": "ada@example.com", "password": "longenough",
                                          "phone": "12345678"})
    assert r.status_code == 400 and "phone" in r.json()["detail"].lower()


def test_signup_existing_email(monkeypatch):
    async def fake_sign_up(email, password, data, redirect_to):
        return {"id": "u1", "email": email, "identities": []}
    monkeypatch.setattr(auth_router.supabase_auth, "sign_up", fake_sign_up)
    r = client.post("/auth/signup", json={"name": "Ada", "email": "ada@example.com", "password": "longenough",
                                          "phone": "0712345678"})
    assert r.status_code == 409


def test_trading_routes_need_a_token():
    assert client.post("/trades", json={"symbol": "EUR/USD", "direction": "Rise", "stake": 10,
                                        "payout_pct": 88, "duration_s": 6, "entry_price": "1.08"}).status_code == 401
    assert client.post("/trades/OB-XXXXXXX/settle", json={"exit_price": "1.09"}).status_code == 401
    assert client.post("/accounts/demo/reset").status_code == 401


def test_prices_are_read_like_the_chart_writes_them():
    from app.routers.trades import _num, _price
    assert _price("18,642.10") == Decimal("18642.10")
    assert _num(_price("1.08420")) == "1.0842"
    with pytest.raises(Exception):
        _price("abc")


# -------------------------------------------------- usdt, referrals, email --
def test_usdt_exact_amounts_carry_cents():
    from app.services.tron import MICRO, exact_amount
    for _ in range(300):
        a = exact_amount(Decimal("50.00"))
        assert Decimal("50.01") <= a <= Decimal("50.99") and a == a.quantize(Decimal("0.01"))
    # a transfer of 50.37 USDT (6 decimals on chain) matches a request stored as 50.37
    assert Decimal("50370000") / MICRO == Decimal("50.37")
    assert {Decimal("50.37"): 1}.get(Decimal("50370000") / MICRO) == 1


def test_referral_weeks_tiers_and_payday():
    from datetime import date
    from app.services.referrals import payday, period, tier_for, week_of
    assert week_of(date(2026, 9, 23)) == date(2026, 9, 21)          # a Wednesday -> its Monday
    assert payday(date(2026, 9, 14)).date() == date(2026, 9, 24)      # week of the 14th pays Thursday 24th
    assert period(date(2026, 9, 14)) == "14-20 Sep 2026"
    assert period(date(2026, 9, 28)) == "28 Sep - 4 Oct 2026"
    assert (tier_for(0), tier_for(1), tier_for(10), tier_for(50)) == (0, 20, 28, 35)


def test_email_page_escapes_and_brands():
    from app.services.notify import _page
    html = _page("Deposit <b>", ["Hello"], [("Credited", "$5.00")], ("Open", "https://x.test/cashier"))
    assert "Deposit &lt;b&gt;" in html and "$5.00" in html and "https://x.test/cashier" in html


def test_market_routes_are_public_and_empty_without_data(monkeypatch):
    from app.routers import market
    async def nothing():
        return []
    monkeypatch.setattr(market, "_cache", {})
    monkeypatch.setattr(market, "_fetch_news", nothing)
    monkeypatch.setattr(market, "_fetch_calendar", nothing)
    assert client.get("/news").json() is None
    assert client.get("/calendar", params={"range": "week"}).json() is None



# ------------------------------------------------ preferences and security --
def test_security_routes_need_a_token():
    for method, path, body in [("post", "/security/password", {"current_password": "a", "new_password": "longenough"}),
                               ("post", "/security/2fa/start", {"channel": "email"}),
                               ("post", "/auth/2fa/verify", {"code": "123456"}),
                               ("post", "/auth/2fa/send", None),
                               ("post", "/sessions/revoke-others", None),
                               ("put", "/preferences/limits", {"deposit_daily": 100})]:
        r = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
        assert r.status_code == 401, path


def test_codes_are_hashed_salted_and_masked():
    from app.services.otp import _hash, mask
    assert _hash("aa", "123456") != _hash("bb", "123456")
    assert len(_hash("aa", "123456")) == 64
    assert mask("email", "amara@mail.com") == "am•••@mail.com"
    assert mask("sms", "+254712345412") == "+254•••412"


def test_devices_are_named_from_the_browser():
    from app.services.sessions import device_of
    assert device_of("Mozilla/5.0 (Windows NT 10.0) AppleWebKit Chrome/140 Safari/537") == "Chrome · Windows"
    assert device_of("Mozilla/5.0 (iPhone; CPU iPhone OS 18) AppleWebKit Version/18 Mobile Safari/604") == "Safari · iOS"
    assert device_of("") == "Browser"


def test_pause_rules(monkeypatch):
    from app.routers import account
    from app import security
    async def fake_user(token):
        return security.AuthUser(id="u1", email="a@b.co", token=token)
    async def no_check(*a, **k):
        return None
    monkeypatch.setattr(security, "verify", fake_user)
    monkeypatch.setattr("app.services.sessions.check", no_check)
    h = {"Authorization": "Bearer x"}
    r = client.post("/preferences/pause", json={"kind": "cooling_off", "days": 60}, headers=h)
    assert r.status_code == 400 and "42 days" in r.json()["detail"]
    r = client.post("/preferences/pause", json={"kind": "self_exclusion", "days": 30}, headers=h)
    assert r.status_code == 400 and "six months" in r.json()["detail"]


# ------------------------------------------------------------------ support --
def test_support_chat_needs_sign_in():
    assert client.post("/support/chat", json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 401


def test_support_rate_limit():
    from app.routers import support
    for _ in range(support.PER_WINDOW):
        assert support._allow("u-test")
    assert not support._allow("u-test")


def test_kora_checkout_reference_maps_back():
    assert kora.our_reference("DP-ABC123" + kora.CHECKOUT_SUFFIX) == "DP-ABC123"
    assert kora.our_reference("DP-ABC123") == "DP-ABC123"


def test_mpesa_ready_falls_back_to_payhero():
    from app.config import Settings
    assert not Settings(_env_file=None).mpesa_ready
    assert not Settings(_env_file=None, kora_secret_key="sk").mpesa_ready      # PayHero is the default
    assert Settings(_env_file=None, mpesa_provider="kora", kora_secret_key="sk").mpesa_ready
    assert Settings(_env_file=None, payhero_api_username="u", payhero_api_password="p", payhero_channel_id=1).mpesa_ready


# ------------------------------------------------------------------- status --
def test_status_severity():
    from app.services import monitor
    assert monitor.severity(100) == 0
    assert monitor.severity(98) == 1
    assert monitor.severity(92) == 2
    assert monitor.severity(50) == 3


def test_status_only_checks_what_is_switched_on(monkeypatch):
    from app.services import monitor
    s = get_settings()
    monkeypatch.setattr(s, "groq_api_key", "")
    monkeypatch.setattr(s, "paystack_secret_key", "")
    keys = monitor._checks().keys()
    assert {"api", "trading", "withdraw", "usdt"} <= set(keys)
    assert "chat" not in keys and "card" not in keys


# ------------------------------------------------------ server-side prices --
def test_prices_settle_on_the_last_tick_before_expiry(monkeypatch):
    from decimal import Decimal
    from app.services import prices
    s = prices._series["BTC/USD"]
    s.ticks.clear()
    s.alive_since = 1000.0
    monkeypatch.setattr(prices.time, "time", lambda: 1100.0)
    for t, p in [(1010, "100"), (1020, "101"), (1030, "99")]:
        s.ticks.append((float(t), Decimal(p)))
    assert prices.at("BTC/USD", 1025, opened=1005) == Decimal("101")
    assert prices.at("BTC/USD", 1200, opened=1005) is None          # expiry not reached yet
    assert prices.at("BTC/USD", 1025, opened=995) is None           # feed came up after the contract opened
    assert prices.latest("BTC/USD") is None                          # 70 s old: too stale to open at
    s.alive_since = None
    assert prices.at("BTC/USD", 1025, opened=1005) is None          # feed down: cannot vouch for it


def test_real_trades_refused_without_a_live_price():
    from app.security import current_user, AuthUser
    from app.main import app as the_app
    the_app.dependency_overrides[current_user] = lambda: AuthUser(id="u1", email="a@b.c", token="t")
    try:
        async def ensure(*a, **k):
            return {}
        import app.services.profiles as prof
        orig = prof.for_user
        prof.for_user = ensure
        r = client.post("/trades", json={"account": "real", "symbol": "USD/KES", "direction": "Rise", "stake": 5,
                                         "payout_pct": 100, "duration_s": 6, "entry_price": "1"})
        assert r.status_code == 409 and "paused" in r.json()["detail"]
        r = client.post("/trades", json={"account": "demo", "symbol": "NOT/REAL", "direction": "Rise", "stake": 5,
                                         "payout_pct": 100, "duration_s": 6, "entry_price": "1"})
        assert r.status_code == 400 and "not offered" in r.json()["detail"]
    finally:
        prof.for_user = orig
        the_app.dependency_overrides.clear()


# ------------------------------------------------------------------- admin --
def test_admin_api_is_off_without_a_token(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "admin_token", "")
    assert client.get("/admin/overview", headers={"Authorization": "Bearer anything"}).status_code == 404


def test_admin_api_refuses_wrong_tokens_then_locks_out(monkeypatch):
    from app.config import get_settings
    from app.routers import admin as admin_router
    monkeypatch.setattr(get_settings(), "admin_token", "x" * 40)
    admin_router._misses.clear()
    assert client.get("/admin/overview").status_code == 401
    assert client.get("/admin/overview", headers={"Authorization": "Bearer " + "y" * 40}).status_code == 401
    for _ in range(8):
        client.get("/admin/overview")
    assert client.get("/admin/overview", headers={"Authorization": "Bearer " + "x" * 40}).status_code == 429
    admin_router._misses.clear()


def test_event_log_never_fails_the_request(monkeypatch):
    import asyncio
    from app.services import events

    async def broken(*a, **k):
        raise RuntimeError("database down")
    monkeypatch.setattr(events.db, "run", broken)
    asyncio.run(events.record("mpesa.stk", False, detail="x" * 900))      # no exception


def test_admin_logs_need_the_token(monkeypatch):
    from app.config import get_settings
    from app.routers import admin as admin_router
    monkeypatch.setattr(get_settings(), "admin_token", "x" * 40)
    admin_router._misses.clear()
    assert client.get("/admin/logs").status_code == 401
    assert client.get("/admin/logs/summary").status_code == 401
    admin_router._misses.clear()


def test_generated_prices_stay_sane():
    import random
    from app.services import prices
    rng = random.Random(7)
    for m in prices.MARKETS.values():
        w = prices._Walk(m.base)
        for _ in range(20000):                       # about three hours of ticks
            w.p = prices._step(m, w, rng, prices.TICK_S)
        assert m.base * 0.2 <= w.p <= m.base * 5, m.sym


def test_backfilled_history_is_a_walk_that_ends_at_the_current_price():
    import random, statistics, time
    from app.services import prices
    m = prices.MARKETS["EUR/USD"]
    prices._series[m.sym].ticks.clear()
    prices._backfill(m, 1.1, time.time(), random.Random(5))
    ps = [float(p) for _, p in prices._series[m.sym].ticks]
    assert ps[-1] == 1.1
    steps = [b - a for a, b in zip(ps, ps[1:])]
    # a walk wanders far more than one step's size; noise around one level does not
    assert max(ps) - min(ps) > 10 * statistics.pstdev(steps)
    prices._series[m.sym].ticks.clear()


# --------------------------------------------------------------------- vip --
def test_vip_accounts_cannot_move_money():
    import pytest
    from fastapi import HTTPException
    from app.services import profiles
    profiles.not_vip({"is_vip": False}, "deposit")
    profiles.not_vip({}, "deposit")                                   # before sql/012 runs
    with pytest.raises(HTTPException) as e:
        profiles.not_vip({"is_vip": True}, "withdraw")
    assert e.value.status_code == 403 and "cannot withdraw" in e.value.detail


def test_vip_credits_and_debits_read_right_in_history():
    from datetime import datetime, timezone
    from decimal import Decimal
    from app.routers.payments import public
    row = {"created_at": datetime.now(timezone.utc), "completed_at": None, "reference": "DB-1", "status": "completed",
           "amount_usd": Decimal("50"), "fee_usd": Decimal("0"), "net_usd": Decimal("50"), "local_amount": None,
           "local_currency": None, "destination": "VIP account", "failure_reason": None, "method": "admin"}
    assert public({**row, "type": "debit"})["amount"] == -50
    assert public({**row, "type": "credit"})["amount"] == 50
    assert public({**row, "type": "credit"})["method"] == "obisflow"


def test_admin_vip_changes_need_the_token(monkeypatch):
    from app.config import get_settings
    from app.routers import admin as admin_router
    monkeypatch.setattr(get_settings(), "admin_token", "x" * 40)
    admin_router._misses.clear()
    assert client.post("/admin/users/abc/vip", json={"vip": True}).status_code == 401
    assert client.post("/admin/users/abc/balance", json={"action": "credit", "amount_usd": 10}).status_code == 401
    admin_router._misses.clear()


# ------------------------------------------------------------ expiry --
def test_unfinished_deposits_are_asked_once_more_then_removed(monkeypatch):
    import asyncio
    from app.services import deposits
    old = {"id": 1, "reference": "DP-OLD", "provider": "payhero", "status": "processing", "user_id": "u",
           "amount_usd": 5, "method": "mpesa", "expire_s": 120}
    paid = {**old, "id": 2, "reference": "DP-PAID"}
    deleted, recorded = [], []

    async def many(sql, args=()):
        assert "provider <> 'tron'" in sql
        return [old, paid]

    async def one(sql, args=()):
        deleted.append(args[0])
        return {"reference": "x"}

    async def ask(tx):
        return "completed" if tx["reference"] == "DP-PAID" else "processing"

    async def record(*a, **k):
        recorded.append(k["ref"])

    monkeypatch.setattr(deposits.db, "many", many)
    monkeypatch.setattr(deposits.db, "one", one)
    monkeypatch.setattr(deposits, "_ask", ask)
    monkeypatch.setattr(deposits.events, "record", record)
    assert asyncio.run(deposits.expire()) == 1
    assert deleted == [1] and recorded == ["DP-OLD"]


def test_deposit_expiry_defaults():
    from app.config import Settings
    s = Settings(_env_file=None)
    assert s.deposit_expire_s == 120 and s.checkout_expire_s >= 600


def test_vip_credit_text_names_obisflow(monkeypatch):
    import asyncio
    from decimal import Decimal
    from app.services import notify
    sent = []

    async def person(uid):
        return {"id": uid, "email": "v@x.co", "full_name": "V", "phone": "+254712345678"}

    monkeypatch.setattr(notify, "_person", person)
    monkeypatch.setattr(notify, "sms", lambda uid, kind, to, msg: sent.append((kind, to, msg)))
    tx = {"user_id": "u", "type": "credit", "net_usd": Decimal("500"), "reference": "CR-1"}
    asyncio.run(notify.vip_balance(tx, Decimal("1250")))
    asyncio.run(notify.vip_balance({**tx, "type": "debit", "reference": "DB-1"}, Decimal("750")))
    assert sent[0] == ("vip_credit", "+254712345678",
                       "obisflow: $500.00 credited to your VIP account. Balance $1,250.00. Ref CR-1.")
    assert "debited from" in sent[1][2] and "M-Pesa" not in sent[0][2]


# ----------------------------------------------------------------- scan --
def test_scan_always_answers_with_real_readings():
    import random, time
    from app.services import prices
    now = time.time()
    rng = random.Random(5)
    for m in prices.MARKETS.values():
        prices._backfill(m, m.base, now, rng)
        prices._series[m.sym].alive_since = now - 900
    r = client.get("/signals?limit=6")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 6
    assert rows == sorted(rows, key=lambda x: x["strength"], reverse=True)
    for x in rows:
        assert x["dir"] in ("Rise", "Fall") and 1 <= x["strength"] <= 99
        assert x["sym"] in prices.MARKETS and "15-minute average" in x["why"]



# ------------------------------------------------------- vip m-pesa rail --
class _FakeConn:
    """Just enough of a connection for mpesa_demo.move: one wallet row."""

    def __init__(self, balance, limit=0, used=0):
        self.w = {"balance_minor": balance, "fuliza_limit_minor": limit, "fuliza_used_minor": used}
        self.inserted = None

    async def execute(self, sql, args=()):
        conn = self

        class Cur:
            async def fetchone(self):
                if sql.lstrip().startswith("select"):
                    return dict(conn.w) if conn.w else None
                if "insert into app.mpesa_demo_tx" in sql:
                    from datetime import datetime, timezone
                    conn.inserted = args
                    return {"id": "t1", "kind": args[1], "title": args[2], "subtitle": args[3],
                            "amount_minor": args[4], "balance_after_minor": args[5], "fuliza_after_minor": args[6],
                            "reference": args[7], "created_at": datetime.now(timezone.utc)}

        if sql.lstrip().startswith("update app.mpesa_demo_wallet"):
            self.w.update(balance_minor=args[0], fuliza_used_minor=args[1])
        return Cur()


def test_demo_wallet_fuliza_works_like_the_real_one():
    import asyncio
    from app.services import mpesa_demo as demo
    c = _FakeConn(balance=100_00, limit=500_00)
    m = asyncio.run(demo.move(c, "u", kind="DEPOSIT", amount_minor=300_00, direction="OUT", title="Pay"))
    assert (m["balanceMinor"], m["fulizaUsedMinor"]) == (0, 200_00)     # shortfall drawn from Fuliza
    assert m["tx"]["amountMinor"] == -300_00
    m = asyncio.run(demo.move(c, "u", kind="WITHDRAWAL", amount_minor=250_00, direction="IN", title="In"))
    assert (m["balanceMinor"], m["fulizaUsedMinor"]) == (50_00, 0)      # money in repays Fuliza first
    with pytest.raises(demo.RailError) as e:
        asyncio.run(demo.move(c, "u", kind="DEPOSIT", amount_minor=600_00, direction="OUT", title="Pay"))
    assert e.value.code == "insufficient_funds"


def test_demo_wallet_without_a_wallet_is_refused():
    import asyncio
    from app.services import mpesa_demo as demo
    c = _FakeConn(0)
    c.w = None
    with pytest.raises(demo.RailError) as e:
        asyncio.run(demo.move(c, "u", kind="DEPOSIT", amount_minor=100, direction="OUT", title="x"))
    assert e.value.code == "no_wallet" and e.value.status == 409


def test_handset_answers_in_the_clone_apps_shape():
    r = client.get("/mpesa/account")
    assert r.status_code == 401 and r.json()["ok"] is False
    assert r.json()["error"]["message"] == "This phone is not linked yet."
    r = client.get("/mpesa/account", headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 401 and "Enter the PIN again" in r.json()["error"]["message"]
    r = client.post("/mpesa/link", json={"pin": "12a4"})
    assert r.status_code == 422 and r.json()["error"]["message"] == "Enter the four digit PIN."


def test_demo_receipts_are_laid_out_like_ventis(monkeypatch):
    from app.config import get_settings
    from app.services import mpesa_demo as demo
    s = get_settings()
    monkeypatch.setattr(s, "sms_link", "")
    monkeypatch.setattr(s, "sms_daily_limit_kes", 0)
    tx = {"kind": "DEPOSIT", "amountMinor": -129500, "balanceAfterMinor": 1000000, "reference": "TK3M9QX2LA",
          "subtitle": "Trading deposit", "at": "2026-11-02T12:15:00+00:00"}
    msg = demo.message_for(tx, {"phone": "254712345678"}, 0)
    assert msg == ("TK3M9QX2LA Confirmed. Ksh1,295.00 sent to OBISFLOW for account 2547*****678 on 2/11/26 at "
                   "3:15 PM. New wallet balance is Ksh10,000.00. Transaction cost, Ksh0.00.")
    assert "Safaricom" not in msg and "M-PESA" not in msg
    assert "Fuliza outstanding is Ksh50.00" in demo.message_for({**tx, "kind": "WITHDRAWAL"}, {}, 5000)

    monkeypatch.setattr(s, "sms_link", "https://obisflow.com")
    monkeypatch.setattr(s, "sms_daily_limit_kes", 489800)
    msg = demo.message_for({**tx, "kind": "WITHDRAWAL"}, {}, 0)
    assert msg.endswith("Wallet daily limit is Ksh489,800.00. See all your balances now https://obisflow.com")


def test_reference_prefix_comes_from_render(monkeypatch):
    from app.config import get_settings
    from app.services import mpesa_demo as demo
    s = get_settings()
    monkeypatch.setattr(s, "reference_prefix", "")
    r = demo.demo_reference()
    assert r.startswith("T") and len(r) == 10 and r.isalnum()
    monkeypatch.setattr(s, "reference_prefix", " ob-1x9 ")
    r = demo.demo_reference()
    assert r.startswith("OB1X") and len(r) == 10


def test_sms_gateway_prefers_celcom_unless_told_otherwise():
    from app.config import Settings
    at = dict(at_username="app", at_api_key="k")
    cel = dict(celcom_api_key="k", celcom_partner_id="1", celcom_shortcode="OBIS")
    assert Settings(_env_file=None).sms_gateway is None
    assert Settings(_env_file=None, **at).sms_gateway == "africastalking"
    assert Settings(_env_file=None, **at, **cel).sms_gateway == "celcom"
    assert Settings(_env_file=None, **at, **cel, sms_provider="africastalking").sms_gateway == "africastalking"
    assert Settings(_env_file=None, **at, celcom_api_key="k").sms_gateway == "africastalking"   # half-set Celcom ignored


def test_nexas_sms_variable_names_work(monkeypatch):
    from app.config import Settings
    monkeypatch.setenv("AFRICASTALKING_USERNAME", "sandbox")
    monkeypatch.setenv("AFRICASTALKING_API_KEY", "atsk_x")
    s = Settings(_env_file=None)
    assert s.at_username == "sandbox" and s.at_ready


def test_celcom_reply_is_read_with_either_spelling(monkeypatch):
    import asyncio
    import httpx
    from app.config import get_settings
    from app.services import sms
    s = get_settings()
    for k, v in dict(celcom_api_key="k", celcom_partner_id="1", celcom_shortcode="OBIS", sms_provider="auto").items():
        monkeypatch.setattr(s, k, v)
    replies = iter([{"responses": [{"response-code": 200, "response-description": "Success", "messageid": 9}]},
                    {"responses": [{"respose-code": "1006", "respose-description": "Invalid credentials"}]}])

    async def post(self, url, **kw):
        assert url.endswith("/sendsms/") and kw["json"]["mobile"] == "254712345678"
        return httpx.Response(200, json=next(replies))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    ok = asyncio.run(sms.send("0712 345 678", "hi"))
    assert ok["ok"] and ok["provider"] == "Celcom" and ok["message_id"] == 9
    no = asyncio.run(sms.send("0712345678", "hi"))
    assert no["status"] == "refused" and "Invalid credentials (1006)" in no["detail"]
    assert asyncio.run(sms.send("12", "hi"))["status"] == "refused"


def test_admin_wallet_routes_need_the_token(monkeypatch):
    from app.config import get_settings
    from app.routers import admin as admin_router
    monkeypatch.setattr(get_settings(), "admin_token", "x" * 40)
    admin_router._misses.clear()
    assert client.get("/admin/users/abc/wallet").status_code == 401
    assert client.post("/admin/users/abc/wallet", json={"pin": "1234"}).status_code == 401
    assert client.post("/admin/users/abc/wallet/test-sms", json={}).status_code == 401
    admin_router._misses.clear()


def test_staged_contracts_win_at_the_set_rate_and_say_so(monkeypatch):
    import asyncio
    from datetime import datetime, timezone
    from app.config import get_settings
    from app.routers import trades

    class Conn:
        async def execute(self, sql, args=()):
            class Cur:
                async def fetchone(self_):
                    if sql.lstrip().startswith("update app.trades"):
                        return {**t, "status": args[0], "exit_price": args[1], "returned": args[2],
                                "profit": args[3], "settled_by": args[4]}
                    return {"balance": Decimal("100")}
            return Cur()

    now = datetime.now(timezone.utc)
    t = {"id": 1, "ref": "OB-1", "symbol": "EUR/USD", "direction": "Rise", "stake": Decimal("10"),
         "payout_pct": Decimal("80"), "entry_price": Decimal("1.1000"), "price_source": "server", "staged": True,
         "account_id": "a", "account_kind": "real", "opened_at": now, "expires_at": now, "settled_at": now}
    monkeypatch.setattr(trades, "_server_exit", lambda _t: Decimal("1.0990"))     # the price says: lost
    monkeypatch.setattr(get_settings(), "staged_win_pct", 100.0)
    row, _ = asyncio.run(trades._settle(Conn(), t, exit_price=None, by="price"))
    assert row["status"] == "won" and row["settled_by"] == "staged" and row["exit_price"] == Decimal("1.0990")
    assert trades.public(row)["staged"] is True
    monkeypatch.setattr(get_settings(), "staged_win_pct", 0.0)
    row, _ = asyncio.run(trades._settle(Conn(), t, exit_price=None, by="price"))
    assert row["status"] == "lost"
    row, _ = asyncio.run(trades._settle(Conn(), {**t, "staged": False}, exit_price=None, by="price"))
    assert row["status"] == "lost" and row["settled_by"] == "price"


def test_profile_shows_staged_only_for_a_vip():
    from datetime import datetime, timezone
    from app.services import profiles
    base = {"id": "u", "email": "a@b.co", "full_name": "A", "phone": "", "country_code": None, "currency": "USD",
            "referral_code": "ORBIS-AAAAA", "created_at": datetime.now(timezone.utc)}
    assert profiles.public({**base, "is_vip": True, "staged_results": True})["staged"] is True
    assert profiles.public({**base, "is_vip": False, "staged_results": True})["staged"] is False
    assert profiles.public(base)["staged"] is False
