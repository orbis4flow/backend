"""Deposits (M-Pesa: Kora's push, then Kora's checkout, then PayHero, each
tried when the one before is refused; MPESA_PROVIDER=payhero uses PayHero only.
Cards via Paystack), withdrawals, and history.

Withdrawals are manual: the balance is taken when the user asks, the request
waits in review, and a person pays it and marks it done (or rejects it and
refunds) with sql/admin/withdrawals.sql.

Limits: deposits from MIN_DEPOSIT_USD, withdrawals from MIN_WITHDRAW_USD
with WITHDRAW_FEE_USD charged on top of the amount.

VIP accounts (sql/013_vip_mpesa.sql) use the same two M-Pesa endpoints, and
the cashier cannot tell the difference: the deposit comes off the M-Pesa demo
wallet the clone app shows and is credited at once, and a withdrawal is paid
onto that wallet at once. Which rail is decided here, from the profile, never
by the browser. Cards and USDT stay closed to VIPs.
"""
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .. import db
from ..config import get_settings
from ..security import AuthUser, current_user
from psycopg.errors import UniqueViolation

from ..services import events, kora, ledger, limits, mpesa_demo, notify, otp, payhero, paystack, profiles, settle, tron, verification
from ..util import kenyan_msisdn, kes_down, kes_up, mask_phone, reference, show_date, usd
from .payment_methods import upsert_mpesa

router = APIRouter(tags=["payments"])
log = logging.getLogger("obisflow.payments")


def _ms(start: float) -> int:
    """Milliseconds since `start`, for how long a provider took (services/events.py)."""
    return int((time.monotonic() - start) * 1000)

METHOD_LABEL = {"mpesa": "M-Pesa", "card": "Card", "bank": "Bank transfer", "usdt": "USDT (TRC-20)",
                "referral": "Referral earnings", "admin": "obisflow"}
TYPE_LABEL = {"deposit": "Deposit", "withdrawal": "Withdrawal", "referral": "Referral",
              "credit": "VIP credit", "debit": "VIP debit"}
STATUS_LABEL = {"pending": "Pending", "processing": "Processing", "review": "In review",
                "completed": "Completed", "failed": "Failed", "cancelled": "Cancelled"}


class MpesaDeposit(BaseModel):
    amount_usd: float = Field(gt=0)
    phone: str | None = Field(default=None, max_length=20)
    payment_method_id: str | None = None


class CardDeposit(BaseModel):
    amount_usd: float = Field(gt=0)


class UsdtDeposit(BaseModel):
    amount_usd: float = Field(gt=0)


class Withdrawal(BaseModel):
    amount_usd: float = Field(gt=0)
    payment_method_id: str
    otp_code: str | None = Field(default=None, max_length=12)


def public(t: dict) -> dict:
    sign = -1 if t["type"] in ("withdrawal", "debit") else 1
    return {
        # for display, as the cashier table reads it
        "when": show_date(t["created_at"]),
        "type": TYPE_LABEL[t["type"]],
        "method": METHOD_LABEL[t["method"]],
        "ref": t["reference"],
        "status": STATUS_LABEL[t["status"]],
        "amount": float(t["net_usd"]) * sign,
        # raw, for code
        "reference": t["reference"],
        "kind": t["type"],
        "state": t["status"],
        "amountUsd": float(t["amount_usd"]),
        "feeUsd": float(t["fee_usd"]),
        "netUsd": float(t["net_usd"]),
        "localAmount": float(t["local_amount"]) if t["local_amount"] is not None else None,
        "localCurrency": t["local_currency"],
        "destination": t["destination"],
        "failureReason": t["failure_reason"],
        "createdAt": t["created_at"].isoformat(),
        "completedAt": t["completed_at"].isoformat() if t["completed_at"] else None,
    }


def _deposit_amount(value: float) -> Decimal:
    s = get_settings()
    amount = usd(value)
    # MIN_DEPOSIT_USD=0 turns the server's minimum off: the site in front decides its own
    if s.min_deposit_usd > 0 and amount < usd(s.min_deposit_usd):
        raise HTTPException(status_code=400, detail=f"The minimum deposit is ${s.min_deposit_usd:,.2f}.")
    if amount > usd(s.max_deposit_usd):
        raise HTTPException(status_code=400, detail=f"The most you can deposit at once is ${s.max_deposit_usd:,.2f}.")
    return amount


async def _insert(conn, **f) -> dict:
    cols = ", ".join(f)
    vals = ", ".join(f"%({k})s" for k in f)
    cur = await conn.execute(f"insert into app.transactions ({cols}) values ({vals}) returning *", f)
    return await cur.fetchone()


@router.get("/rates")
async def rates():
    s = get_settings()
    return {"USD_KES": s.usd_kes_rate, "minDepositUsd": s.min_deposit_usd,
            "minWithdrawUsd": s.min_withdraw_usd, "withdrawFeeUsd": s.withdraw_fee_usd,
            "cardFeePct": s.card_fee_pct}


# ------------------------------------------------------------------ M-Pesa --
async def _deposit_msisdn(body: MpesaDeposit, user: AuthUser, p: dict, fallback: str | None = None) -> str:
    if body.payment_method_id:
        m = await db.one(
            """select * from app.payment_methods where id = %s and user_id = %s and kind = 'mpesa'
                and removed_at is null and status <> 'disabled'""", (body.payment_method_id, user.id))
        if not m:
            raise HTTPException(status_code=404, detail="That M-Pesa number was not found.")
        return m["fingerprint"]
    msisdn = kenyan_msisdn(body.phone or p["phone"] or fallback or "")
    if not msisdn:
        raise HTTPException(status_code=400, detail="Enter the Safaricom number to send the prompt to.")
    return msisdn


@router.post("/payments/deposit/mpesa", status_code=201)
async def deposit_mpesa(body: MpesaDeposit, user: AuthUser = Depends(current_user)):
    s = get_settings()
    p = await profiles.for_user(user)
    if p.get("is_vip"):
        return await _vip_deposit(body, user, p)
    if not s.mpesa_ready:
        raise HTTPException(status_code=503, detail="M-Pesa deposits are not switched on yet.")
    amount = _deposit_amount(body.amount_usd)
    await limits.can_deposit(user.id, amount)
    msisdn = await _deposit_msisdn(body, user, p)

    method = await upsert_mpesa(user.id, msisdn, p["full_name"])
    kes = kes_up(amount, s.usd_kes_rate)
    ref = reference("DP")
    provider = "kora" if s.mpesa_uses_kora and s.kora_ready else "payhero"
    async with db.tx() as conn:
        tx = await _insert(conn, user_id=user.id, account_id=await profiles.real_account_id(user.id, conn),
                           payment_method_id=method["id"], type="deposit", method="mpesa", provider=provider,
                           amount_usd=amount, fee_usd=Decimal("0"), net_usd=amount, local_amount=kes,
                           local_currency="KES", fx_rate=Decimal(str(s.usd_kes_rate)), reference=ref,
                           destination=mask_phone(msisdn), meta=Jsonb({}))

    name = p["full_name"] or p["email"]
    tried: list[str] = []

    async def processing(provider: str, pref: str | None, meta: dict) -> dict:
        return await db.one(
            """update app.transactions set status = 'processing', provider = %s, provider_ref = %s, meta = meta || %s
                where reference = %s and status = 'pending' returning *""",
            (provider, pref, Jsonb(meta), ref)) or tx

    if provider == "kora":
        # 1 · Kora's push, straight to the phone
        t0 = time.monotonic()
        try:
            res = await kora.stk_push(amount_kes=kes, msisdn=msisdn, reference=ref, customer_name=name, email=p["email"])
            # Kora says how the charge is approved: a prompt on the phone, a page to
            # open, or an OTP first. Only STK_PROMPT means a prompt is on its way.
            model = str(res.get("auth_model") or "STK_PROMPT").upper()
            if model == "STK_PROMPT":
                await events.record("mpesa.stk", True, provider="kora", ref=ref, user_id=user.id, ms=_ms(t0),
                                    detail=f"prompt sent to {mask_phone(msisdn)}")
                return public(await processing("kora", res.get("transaction_reference") or ref, {"stk": res, "kora_ref": ref}))
            page = (res.get("authorization") or {}).get("redirect_url")
            if model == "REDIRECT" and page:
                await events.record("mpesa.stk", True, provider="kora", ref=ref, user_id=user.id, ms=_ms(t0),
                                    detail="Kora asked for its own page (REDIRECT); sent the user there")
                out = public(await processing("kora", res.get("transaction_reference") or ref, {"stk": res, "kora_ref": ref}))
                out["checkoutUrl"] = page
                return out
            # an OTP the cashier cannot collect: Kora's checkout page asks for it instead
            await events.record("mpesa.stk", False, provider="kora", ref=ref, user_id=user.id, ms=_ms(t0),
                                detail=f"no prompt sent: Kora wants {model} first; trying Kora's checkout page")
            tried.append(f"Kora push: needs {model}")
        except kora.KoraError as e:
            log.warning("kora push refused for %s: %s", ref, e)
            await events.record("mpesa.stk", False, provider="kora", ref=ref, user_id=user.id, ms=_ms(t0), detail=str(e))
            tried.append(f"Kora push: {e}")

        # 2 · Kora's hosted checkout; the user pays on Kora's page and comes back
        kref = ref + kora.CHECKOUT_SUFFIX
        t0 = time.monotonic()
        try:
            res = await kora.checkout(amount_kes=kes, reference=kref, customer_name=name, email=p["email"],
                                      redirect_url=f"{s.frontend_url}/cashier?deposit={ref}")
            out = public(await processing("kora", kref, {"checkout": res, "kora_ref": kref}))
            out["checkoutUrl"] = res["checkout_url"]
            await events.record("mpesa.checkout", True, provider="kora", ref=ref, user_id=user.id, ms=_ms(t0),
                                detail="no prompt from the push, sent to Kora's checkout page")
            return out
        except (kora.KoraError, KeyError) as e:
            log.warning("kora checkout refused for %s: %s", ref, e)
            await events.record("mpesa.checkout", False, provider="kora", ref=ref, user_id=user.id, ms=_ms(t0),
                                detail=str(e))
            tried.append(f"Kora checkout: {e}")

    # 3 · PayHero's push
    if s.payhero_ready:
        t0 = time.monotonic()
        try:
            res = await payhero.stk_push(amount_kes=kes, msisdn=msisdn, reference=ref, customer_name=name)
            await events.record("mpesa.stk", True, provider="payhero", ref=ref, user_id=user.id, ms=_ms(t0),
                                detail=f"prompt sent to {mask_phone(msisdn)}")
            return public(await processing("payhero", res.get("reference") or res.get("CheckoutRequestID"), {"stk": res}))
        except payhero.PayHeroError as e:
            log.warning("payhero push refused for %s: %s", ref, e)
            await events.record("mpesa.stk", False, provider="payhero", ref=ref, user_id=user.id, ms=_ms(t0), detail=str(e))
            tried.append(f"PayHero: {e}")

    await ledger.fail_deposit(ref, "; ".join(tried) or "No M-Pesa provider is available")
    raise HTTPException(status_code=502, detail="The M-Pesa payment could not be started. Try again in a few minutes.")


async def _vip_deposit(body: MpesaDeposit, user: AuthUser, p: dict) -> dict:
    """A VIP's M-Pesa deposit, off the demo wallet (services/mpesa_demo.py).
    The wallet is debited, the deposit written and the balance credited in one
    database transaction, so either all of it happens or none of it does. It
    answers completed, so the cashier's first poll finds it done."""
    s = get_settings()
    amount = _deposit_amount(body.amount_usd)
    await limits.can_deposit(user.id, amount)
    wallet = await mpesa_demo.wallet_for(user.id)
    if not wallet:
        raise mpesa_demo.no_wallet()
    msisdn = await _deposit_msisdn(body, user, p, wallet["phone"])
    method = await upsert_mpesa(user.id, msisdn, p["full_name"])
    kes = kes_up(amount, s.usd_kes_rate)
    ref = reference("DP")
    t0 = time.monotonic()
    try:
        async with db.tx() as conn:
            moved = await mpesa_demo.move(conn, user.id, kind="DEPOSIT", amount_minor=kes * 100, direction="OUT",
                                          title=f"Pay to {s.vip_merchant}", subtitle="Trading deposit",
                                          reference=mpesa_demo.demo_reference())
            account_id = await profiles.real_account_id(user.id, conn)
            tx = await _insert(conn, user_id=user.id, account_id=account_id, payment_method_id=method["id"],
                               type="deposit", method="mpesa", provider="mpesa_demo", status="completed",
                               amount_usd=amount, fee_usd=Decimal("0"), net_usd=amount, local_amount=kes,
                               local_currency="KES", fx_rate=Decimal(str(s.usd_kes_rate)), reference=ref,
                               provider_ref=moved["tx"]["id"], provider_receipt=moved["tx"]["reference"],
                               destination=mask_phone(msisdn), completed_at=datetime.now(timezone.utc),
                               meta=Jsonb({"rail": "mpesa_demo", "handset_balance_minor": moved["balanceMinor"]}))
            await conn.execute("update app.accounts set balance = balance + %s where id = %s", (amount, account_id))
    except mpesa_demo.RailError as e:
        await events.record("mpesa.payment", False, provider="mpesa_demo", ref=ref, user_id=user.id, ms=_ms(t0),
                            detail=f"VIP deposit refused: {e.message}")
        raise
    await ledger.verify_method(method["id"])
    mpesa_demo.notify_moved(moved)
    await events.record("mpesa.payment", True, provider="mpesa_demo", ref=ref, user_id=user.id, ms=_ms(t0),
                        detail=f"VIP deposit, ${amount} (KSh {kes:,}) off the demo wallet")
    return public(tx)


# -------------------------------------------------------------------- card --
@router.post("/payments/deposit/card", status_code=201)
async def deposit_card(body: CardDeposit, user: AuthUser = Depends(current_user)):
    s = get_settings()
    if not s.paystack_ready:
        raise HTTPException(status_code=503, detail="Card deposits are not switched on yet.")
    p = await profiles.for_user(user)
    profiles.not_vip(p, "deposit")
    amount = _deposit_amount(body.amount_usd)
    await limits.can_deposit(user.id, amount)
    fee = usd(amount * Decimal(str(s.card_fee_pct)) / 100)
    currency = s.paystack_currency.upper()
    if currency == "USD":
        local, minor = amount, int(amount * 100)
    else:
        kes = kes_up(amount, s.usd_kes_rate)
        local, minor = Decimal(kes), kes * 100

    ref = reference("DP")
    async with db.tx() as conn:
        await _insert(conn, user_id=user.id, account_id=await profiles.real_account_id(user.id, conn),
                      type="deposit", method="card", provider="paystack", amount_usd=amount, fee_usd=fee,
                      net_usd=amount - fee, local_amount=local, local_currency=currency,
                      fx_rate=Decimal(str(s.usd_kes_rate)) if currency != "USD" else None, reference=ref,
                      meta=Jsonb({"amount_minor": minor, "currency": currency}))

    t0 = time.monotonic()
    try:
        res = await paystack.initialize(
            email=p["email"], amount_minor=minor, currency=currency, reference=ref,
            callback_url=f"{s.frontend_url}/cashier?deposit={ref}",
            metadata={"user_id": user.id, "reference": ref, "amount_usd": str(amount)})
    except paystack.PaystackError as e:
        await events.record("card.checkout", False, provider="paystack", ref=ref, user_id=user.id, ms=_ms(t0), detail=str(e))
        await ledger.fail_deposit(ref, str(e))
        raise HTTPException(status_code=502, detail=f"Card checkout could not be opened: {e}")
    await events.record("card.checkout", True, provider="paystack", ref=ref, user_id=user.id, ms=_ms(t0),
                        detail=f"checkout opened for {currency} {local}")

    await db.run("update app.transactions set provider_ref = %s, meta = meta || %s where reference = %s",
                 (res.get("reference") or ref, Jsonb({"access_code": res.get("access_code")}), ref))
    # access_code opens Paystack's inline popup on our own page; the URL is the fallback
    return {"reference": ref, "authorization_url": res["authorization_url"], "access_code": res.get("access_code"),
            "amountUsd": float(amount), "feeUsd": float(fee), "creditedUsd": float(amount - fee),
            "localAmount": float(local), "localCurrency": currency}


# -------------------------------------------------------------------- USDT --
@router.post("/payments/deposit/usdt", status_code=201)
async def deposit_usdt(body: UsdtDeposit, user: AuthUser = Depends(current_user)):
    """An exact amount to send. The deposit credits itself when a confirmed
    transfer of exactly that much reaches the address (services/tron.py)."""
    s = get_settings()
    profiles.not_vip(await profiles.for_user(user), "deposit")
    base = _deposit_amount(body.amount_usd)
    await limits.can_deposit(user.id, base + 1)          # the exact amount can be up to 99 cents more
    for _ in range(12):
        exact = tron.exact_amount(base)
        ref = reference("DP")
        try:
            async with db.tx() as conn:
                await _insert(conn, user_id=user.id, account_id=await profiles.real_account_id(user.id, conn),
                              type="deposit", method="usdt", provider="tron", amount_usd=exact,
                              fee_usd=Decimal("0"), net_usd=exact, local_amount=exact, local_currency="USDT",
                              fx_rate=Decimal("1"), reference=ref, destination=s.usdt_deposit_address,
                              meta=Jsonb({"network": "TRC-20"}))
            break
        except UniqueViolation:                      # that exact amount is already open: draw again
            continue
    else:
        raise HTTPException(status_code=503, detail="Too many USDT deposits are open right now. Try again shortly.")
    tx = await db.one("select * from app.transactions where reference = %s", (ref,))
    out = public(tx)
    out.update({"address": s.usdt_deposit_address, "network": "TRC-20", "amountUsdt": f"{exact:.2f}",
                "expiresAt": (tx["created_at"] + timedelta(minutes=s.usdt_request_minutes)).isoformat()})
    return out


# ------------------------------------------------------------ withdrawals --
async def _confirm_withdrawal(user: AuthUser, code: str | None) -> None:
    """With withdrawal confirmation on (the default), a withdrawal needs a code
    sent to the account's own email or phone. Asked without one, the code goes
    out and the answer is 428, which the UI turns into a code box."""
    try:
        p = await db.one("select withdrawal_confirm, twofa_enabled, twofa_channel from app.preferences "
                         "where user_id = %s", (user.id,))
    except Exception:                                   # sql/005 not run yet
        return
    if p is not None and not p["withdrawal_confirm"]:
        return
    channel = (p and p["twofa_enabled"] and p["twofa_channel"]) or "email"
    s = get_settings()
    if not (s.sms_ready if channel == "sms" else s.email_ready):
        # no way to deliver a code yet (no Resend / Africa's Talking key): the
        # withdrawal still waits for manual review, so it goes ahead
        logging.getLogger("obisflow.payments").warning("withdrawal code skipped: no %s provider", channel)
        return
    if not code:
        sent = await otp.issue(user.id, "withdrawal", channel)
        raise HTTPException(status_code=428, detail=f"Enter the code we sent to {sent['to']} to confirm this withdrawal.",
                            headers={"X-Orbis-Otp": "withdrawal"})
    await otp.check(user.id, "withdrawal", code)


@router.post("/payments/withdraw", status_code=201)
async def withdraw(body: Withdrawal, user: AuthUser = Depends(current_user)):
    s = get_settings()
    p = await profiles.for_user(user)
    amount = usd(body.amount_usd)
    fee = usd(s.withdraw_fee_usd)
    # MIN_WITHDRAW_USD=0 turns the server's minimum off, as for deposits
    if s.min_withdraw_usd > 0 and amount < usd(s.min_withdraw_usd):
        raise HTTPException(status_code=400,
                            detail=f"The minimum withdrawal is ${s.min_withdraw_usd:,.2f}, plus the ${fee} fee.")
    total = amount + fee

    m = await db.one("select * from app.payment_methods where id = %s and user_id = %s and removed_at is null",
                     (body.payment_method_id, user.id))
    if not m or m["status"] == "disabled":
        raise HTTPException(status_code=404, detail="That payment method was not found.")
    if m["kind"] == "card":
        raise HTTPException(status_code=400, detail="Cards cannot receive withdrawals. Choose M-Pesa, a bank or a wallet.")
    if p.get("is_vip"):
        return await _vip_withdraw(user, m, amount, fee)
    if not await verification.identity_approved(user.id):
        raise HTTPException(status_code=403, detail=(
            "Verify your identity before you withdraw. Send a photo of your ID or passport from the Verification "
            "page; it is usually reviewed within a working day."), headers={"X-Orbis-Verify": "identity"})
    if m["status"] != "verified":
        raise HTTPException(status_code=400, detail=(
            "Make one deposit from this M-Pesa number first. That confirms it is yours."
            if m["kind"] == "mpesa" else "This method is still being verified. It usually takes a working day."))

    await _confirm_withdrawal(user, body.otp_code)
    kes = kes_down(amount, s.usd_kes_rate) if m["kind"] == "mpesa" else None
    ref = reference("WD")

    async with db.tx() as conn:
        account = await ledger.debit_for_withdrawal(conn, user.id, total)
        if not account:
            raise HTTPException(status_code=400,
                                detail=f"Not enough balance. You need ${total:,.2f}: the amount plus the ${fee} fee.")
        tx = await _insert(conn, user_id=user.id, account_id=account, payment_method_id=m["id"],
                           type="withdrawal", method=m["kind"], provider="manual",
                           status="review", amount_usd=amount, fee_usd=fee,
                           net_usd=total, local_amount=kes, local_currency="KES" if kes is not None else None,
                           fx_rate=Decimal(str(s.usd_kes_rate)) if kes is not None else None,
                           reference=ref, destination=m["masked"], meta=Jsonb({}))

    notify._later(notify.withdrawal_requested(tx))
    await events.record("withdrawal.request", True, provider=m["kind"], ref=ref, user_id=user.id,
                        detail=f"${amount} to {m['masked']}, waiting for review")
    return public(tx)


async def _vip_withdraw(user: AuthUser, m: dict, amount: Decimal, fee: Decimal) -> dict:
    """A VIP's withdrawal, paid onto the demo wallet at once: the balance is
    taken, the withdrawal written as completed and the wallet credited in one
    database transaction. No code step and no review, since no money leaves."""
    s = get_settings()
    total = amount + fee
    kes = kes_down(amount, s.usd_kes_rate)
    ref = reference("WD")
    async with db.tx() as conn:
        account = await ledger.debit_for_withdrawal(conn, user.id, total)
        if not account:
            raise HTTPException(status_code=400,
                                detail=f"Not enough balance. You need ${total:,.2f}: the amount plus the ${fee} fee.")
        moved = await mpesa_demo.move(conn, user.id, kind="WITHDRAWAL", amount_minor=kes * 100, direction="IN",
                                      title=f"Received from {s.vip_merchant}", subtitle="Trading withdrawal",
                                      reference=mpesa_demo.demo_reference())
        tx = await _insert(conn, user_id=user.id, account_id=account, payment_method_id=m["id"],
                           type="withdrawal", method="mpesa", provider="mpesa_demo", status="completed",
                           amount_usd=amount, fee_usd=fee, net_usd=total, local_amount=kes, local_currency="KES",
                           fx_rate=Decimal(str(s.usd_kes_rate)), reference=ref, provider_ref=moved["tx"]["id"],
                           provider_receipt=moved["tx"]["reference"], destination="M-Pesa demo wallet",
                           completed_at=datetime.now(timezone.utc),
                           meta=Jsonb({"rail": "mpesa_demo", "handset_balance_minor": moved["balanceMinor"]}))
    mpesa_demo.notify_moved(moved)
    await events.record("withdrawal.request", True, provider="mpesa_demo", ref=ref, user_id=user.id,
                        detail=f"VIP withdrawal, ${amount} (KSh {kes:,}) paid onto the demo wallet")
    return public(tx)


# ----------------------------------------------------------------- history --
@router.get("/transactions")
async def transactions(user: AuthUser = Depends(current_user)):
    rows = await db.many(
        "select * from app.transactions where user_id = %s order by created_at desc limit 200", (user.id,))
    return [public(r) for r in rows]


@router.get("/payments/{ref}")
async def payment(ref: str, user: AuthUser = Depends(current_user)):
    """One transaction's state. While it is open, the provider is asked again,
    so the UI can poll this until the payment settles."""
    tx = await db.one("select * from app.transactions where reference = %s and user_id = %s", (ref, user.id))
    if not tx:
        raise HTTPException(status_code=404, detail="That payment was not found. Unfinished deposits are removed, "
                                                    "so start a new one.")
    age = (datetime.now(timezone.utc) - tx["created_at"]).total_seconds()
    if tx["status"] in ("pending", "processing") and (age > 8 or tx["provider"] in ("tron", "paystack")):
        if tx["provider"] == "kora":
            await settle.kora_check(tx)
        elif tx["provider"] == "payhero":
            await settle.payhero_check(tx)
        elif tx["provider"] == "paystack":
            await settle.paystack_check(tx)
        elif tx["provider"] == "tron":
            await tron.scan()
        tx = await db.one("select * from app.transactions where reference = %s", (ref,))
    out = public(tx)
    if tx["status"] == "completed":
        bal = await db.one("select balance from app.accounts where id = %s", (tx["account_id"],))
        out["balance"] = float(bal["balance"])
    return out
