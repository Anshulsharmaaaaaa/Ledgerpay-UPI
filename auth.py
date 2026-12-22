"""Phone OTP login.

A code is six digits, stored only as an HMAC, valid for five minutes, and locked
after five wrong tries. Sessions use random tokens stored only as SHA-256 hashes.
Codes go only to registered numbers, at most three an hour. The answer to a code
request is the same whether or not the number is registered, so the endpoint
cannot be used to find customers.
"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta

from sqlalchemy import DateTime, ForeignKey, String, delete, func, select
from sqlalchemy.orm import Mapped, mapped_column

from . import core, sms
from .core import Account, Base, PaymentError

OTP_TTL = timedelta(minutes=5)
OTP_MAX_TRIES = 5
OTP_PER_HOUR = 3
SESSION_TTL = timedelta(days=7)
_KEY = os.environ.get("OTP_SECRET") or secrets.token_hex(32)  # unset: codes stop working after a restart
sender = sms.default_sender()


class AuthError(Exception):
    """Missing, wrong or expired login. The API returns 401."""


class OtpCode(Base):
    __tablename__ = "otp_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(15), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    tries: Mapped[int] = mapped_column(default=0)
    used: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=core.now)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class LoginSession(Base):
    __tablename__ = "login_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime)


def _code_hash(phone: str, code: str) -> str:
    return hmac.new(_KEY.encode(), f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def request_otp(db, phone: str) -> None:
    if db.scalar(select(Account.id).where(Account.phone == phone)) is None:
        return
    since = core.now() - timedelta(hours=1)
    if db.scalar(select(func.count(OtpCode.id)).where(OtpCode.phone == phone, OtpCode.created_at > since)) >= OTP_PER_HOUR:
        return
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(OtpCode(phone=phone, code_hash=_code_hash(phone, code), expires_at=core.now() + OTP_TTL))
    db.commit()
    sender.send(phone, f"{code} is your moneyledger login code. It expires in 5 minutes. Never share it.")


def verify_otp(db, phone: str, code: str) -> str:
    row = db.scalar(
        select(OtpCode)
        .where(OtpCode.phone == phone, OtpCode.used == False)  # noqa: E712
        .order_by(OtpCode.id.desc())
        .with_for_update()  # stops parallel guessing from bypassing the try limit
    )
    if row is None or core.now() > row.expires_at or row.tries >= OTP_MAX_TRIES:
        raise PaymentError("code is invalid or expired; ask for a new one")
    row.tries += 1
    if not hmac.compare_digest(row.code_hash, _code_hash(phone, code)):
        db.commit()
        raise PaymentError("wrong code")
    row.used = True
    account = db.scalar(select(Account).where(Account.phone == phone))
    token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=_token_hash(token), account_id=account.id,
                        expires_at=core.now() + SESSION_TTL))
    db.commit()
    return token


def account_for_token(db, token: str) -> Account:
    session = db.scalar(select(LoginSession).where(LoginSession.token_hash == _token_hash(token)))
    if session is None or core.now() > session.expires_at:
        raise AuthError("login required")
    return db.get(Account, session.account_id)


def logout(db, token: str) -> None:
    db.execute(delete(LoginSession).where(LoginSession.token_hash == _token_hash(token)))
    db.commit()
