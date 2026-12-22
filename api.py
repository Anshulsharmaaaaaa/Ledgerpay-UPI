"""HTTP layer. Logged-in endpoints take a bearer token from /auth/otp/verify.
Money-moving calls also need the UPI PIN."""
import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode

import segno
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import auth, core, notify
from .core import PaymentError, SessionLocal, init_db, rupees

PAGE = Path(__file__).parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(title="moneyledger", version="0.2.0", lifespan=lifespan)


@app.exception_handler(PaymentError)
async def rejected(_request, exc: PaymentError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(auth.AuthError)
async def unauthenticated(_request, exc: auth.AuthError):
    return JSONResponse(status_code=401, content={"error": str(exc)})


def get_db():
    with SessionLocal() as db:
        yield db


def bearer(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise auth.AuthError("login required")
    return authorization.removeprefix("Bearer ").strip()


def current_account(token: str = Depends(bearer), db: Session = Depends(get_db)) -> core.Account:
    return auth.account_for_token(db, token)


def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
    """Closed unless ADMIN_TOKEN is set. Compared in constant time."""
    expected = os.environ.get("ADMIN_TOKEN", "")
    if not expected or not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="admin token required")


def view(t: core.Txn) -> dict:
    return {
        "id": t.id, "kind": t.kind, "status": t.status, "reason": t.reason or None,
        "amount_paise": t.amount_paise, "note": t.note,
        "payer_vpa": t.payer.vpa, "payee_vpa": t.payee.vpa,
        "created_at": t.created_at.isoformat(),
        "expires_at": t.expires_at.isoformat() if t.expires_at else None,
    }


class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    phone: str = Field(pattern=r"^\d{10}$")
    pin: str = Field(pattern=r"^\d{4}$")
    handle: str = Field(pattern=r"^[a-z0-9._]{3,30}$")
    bank: str


class OtpRequestIn(BaseModel):
    phone: str = Field(pattern=r"^\d{10}$")


class OtpVerifyIn(BaseModel):
    phone: str = Field(pattern=r"^\d{10}$")
    code: str = Field(pattern=r"^\d{6}$")


class TopupIn(BaseModel):
    amount_paise: int = Field(gt=0)


class PayIn(BaseModel):
    pin: str = Field(pattern=r"^\d{4}$")
    payee_vpa: str
    amount_paise: int = Field(gt=0)
    note: str = Field(default="", max_length=60)
    idempotency_key: str | None = Field(default=None, max_length=64)


class CollectIn(BaseModel):
    payer_vpa: str
    amount_paise: int = Field(gt=0)
    note: str = Field(default="", max_length=60)


class RespondIn(BaseModel):
    pin: str = Field(pattern=r"^\d{4}$")
    approve: bool


class DeviceIn(BaseModel):
    token: str = Field(min_length=10, max_length=300)


@app.get("/", include_in_schema=False)
def frontend():
    return FileResponse(PAGE)


@app.post("/users", status_code=201)
def register(body: RegisterIn, db: Session = Depends(get_db)):
    acc = core.register(db, body.name, body.phone, body.pin, body.handle, body.bank)
    return {"vpa": acc.vpa, "name": acc.name, "bank": acc.bank}


@app.get("/accounts/{vpa}")
def lookup(vpa: str, db: Session = Depends(get_db)):
    """Public payee check before paying. Shows name and bank, never balance."""
    acc = core.find_account(db, vpa)
    return {"vpa": acc.vpa, "name": acc.name, "bank": acc.bank}


@app.post("/auth/otp/request", status_code=202)
def otp_request(body: OtpRequestIn, db: Session = Depends(get_db)):
    auth.request_otp(db, body.phone)
    return {"message": "If this number is registered, a code has been sent."}


@app.post("/auth/otp/verify")
def otp_verify(body: OtpVerifyIn, db: Session = Depends(get_db)):
    return {"token": auth.verify_otp(db, body.phone, body.code)}


@app.post("/auth/logout")
def logout(token: str = Depends(bearer), db: Session = Depends(get_db)):
    auth.logout(db, token)
    return {"ok": True}


@app.get("/me")
def me(acc: core.Account = Depends(current_account)):
    return {"vpa": acc.vpa, "name": acc.name, "bank": acc.bank, "balance_paise": acc.balance_paise}


@app.post("/topup")
def topup(body: TopupIn, acc: core.Account = Depends(current_account), db: Session = Depends(get_db)):
    return view(core.topup(db, acc.vpa, body.amount_paise))


@app.post("/pay")
def pay(body: PayIn, acc: core.Account = Depends(current_account), db: Session = Depends(get_db)):
    t, is_new = core.pay(db, acc.vpa, body.pin, body.payee_vpa, body.amount_paise, body.note,
                         body.idempotency_key)
    if is_new and t.status == "SUCCESS":
        notify.notify_account(db, t.payer_id, "Payment sent", f"{rupees(t.amount_paise)} to {t.payee.name}")
        notify.notify_account(db, t.payee_id, "Payment received",
                              f"{rupees(t.amount_paise)} from {t.payer.name}")
    return view(t)


@app.get("/history")
def history(acc: core.Account = Depends(current_account), db: Session = Depends(get_db)):
    return [view(t) for t in core.history(db, acc.vpa)]


@app.post("/collect", status_code=201)
def collect(body: CollectIn, acc: core.Account = Depends(current_account), db: Session = Depends(get_db)):
    t = core.request_collect(db, acc.vpa, body.payer_vpa, body.amount_paise, body.note)
    notify.notify_account(db, t.payer_id, "Payment request", f"{t.payee.name} requests {rupees(t.amount_paise)}")
    return view(t)


@app.get("/collect/pending")
def pending(acc: core.Account = Depends(current_account), db: Session = Depends(get_db)):
    return [view(t) for t in core.pending_collects(db, acc.vpa)]


def _request_outcome(t: core.Txn) -> str:
    amt = rupees(t.amount_paise)
    if t.status == "SUCCESS":
        return f"{t.payer.name} paid your request of {amt}"
    if t.status == "DECLINED":
        return f"{t.payer.name} declined your request of {amt}"
    if t.status == "EXPIRED":
        return f"Your request of {amt} to {t.payer.name} expired"
    return f"Your request of {amt} to {t.payer.name} was not paid: {t.reason}"


@app.post("/collect/{txn_id}/respond")
def respond(txn_id: int, body: RespondIn, acc: core.Account = Depends(current_account),
            db: Session = Depends(get_db)):
    t = core.respond_collect(db, acc.vpa, body.pin, txn_id, body.approve)
    notify.notify_account(db, t.payee_id, "Request update", _request_outcome(t))
    return view(t)


@app.post("/devices", status_code=201)
def device(body: DeviceIn, acc: core.Account = Depends(current_account), db: Session = Depends(get_db)):
    notify.register_device(db, acc.id, body.token)
    return {"ok": True}


@app.get("/qr")
def qr(amount_paise: int | None = Query(default=None, gt=0),
       acc: core.Account = Depends(current_account)):
    """A UPI link for this account, optionally with a fixed amount, and the QR code as SVG."""
    params = {"pa": acc.vpa, "pn": acc.name, "cu": "INR"}
    if amount_paise:
        params["am"] = f"{amount_paise / 100:.2f}"
    uri = "upi://pay?" + urlencode(params)
    return {"uri": uri, "svg": segno.make(uri, error="m").svg_inline(scale=6)}


@app.get("/ledger/check", dependencies=[Depends(require_admin)])
def ledger(db: Session = Depends(get_db)):
    """Audit endpoint. Requires the X-Admin-Token header."""
    problems = core.check_ledger(db)
    return {"ok": not problems, "problems": problems}
