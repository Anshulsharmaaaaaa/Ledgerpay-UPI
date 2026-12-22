"""Money engine for a UPI-style app.

Rules: money is integer paise. Every successful movement writes two ledger
entries that sum to zero. A retry with the same idempotency key never moves
money twice. The UPI PIN is checked on every money-moving call. Too many
payments per minute are rejected. Accounts are locked in id order, so two
transfers in opposite directions queue up instead of deadlocking.
Nothing here knows about HTTP.
"""
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

PAY_LIMIT_PER_MINUTE = 5
COLLECT_TTL = timedelta(minutes=10)
SETTLEMENT = "settlement"  # the bank side of every top-up
BANKS = {"demobank", "alphabank", "betabank"}


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC, works with SQLite


def norm(vpa: str) -> str:
    return vpa.strip().lower()


def rupees(paise: int) -> str:
    return f"₹{paise / 100:,.2f}"


class PaymentError(Exception):
    """Request rejected before any money moved. The API returns 400."""


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    vpa: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(80))
    phone: Mapped[str] = mapped_column(String(15), unique=True)
    bank: Mapped[str] = mapped_column(String(40))
    pin_hash: Mapped[str] = mapped_column(String(200), default="")
    balance_paise: Mapped[int] = mapped_column(BigInteger, default=0)


class Txn(Base):
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))  # TOPUP, PAY, COLLECT
    status: Mapped[str] = mapped_column(String(12))  # PENDING, SUCCESS, FAILED, DECLINED, EXPIRED
    payer_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    payee_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str] = mapped_column(String(60), default="")
    reason: Mapped[str] = mapped_column(String(120), default="")
    idem_key: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    payer: Mapped[Account] = relationship(foreign_keys=[payer_id])
    payee: Mapped[Account] = relationship(foreign_keys=[payee_id])


class Entry(Base):
    __tablename__ = "ledger_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    txn_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    amount_paise: Mapped[int] = mapped_column(BigInteger)  # + credit, - debit
    txn: Mapped[Txn] = relationship()
    account: Mapped[Account] = relationship()


_url = os.environ.get("DATABASE_URL", "sqlite:///upi.db")
# Hosts such as Render hand out postgres:// URLs; SQLAlchemy needs an explicit driver name.
if _url.startswith(("postgres://", "postgresql://")):
    _url = "postgresql+psycopg2://" + _url.split("://", 1)[1]
engine = create_engine(_url, connect_args={"check_same_thread": False} if _url.startswith("sqlite") else {},
                       pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.scalar(select(Account).where(Account.vpa == SETTLEMENT)) is None:
            db.add(Account(vpa=SETTLEMENT, name="Settlement", phone="settlement", bank="RBI-SIM"))
            db.commit()


_ITER = 200_000


def hash_pin(pin: str) -> str:
    salt = os.urandom(16)
    return salt.hex() + "$" + hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, _ITER).hex()


def check_pin(pin: str, stored: str) -> bool:
    if not stored:
        return False
    salt, digest = stored.split("$")
    test = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), _ITER).hex()
    return hmac.compare_digest(test, digest)


def find_account(db, vpa: str) -> Account:
    acc = db.scalar(select(Account).where(Account.vpa == norm(vpa)))
    if acc is None:
        raise PaymentError(f"no account for {vpa}")
    return acc


def _lock(db, *vpas: str) -> dict[str, Account]:
    """Lock the accounts in id order, so two transfers in opposite directions queue
    up instead of deadlocking. SQLite ignores the lock and serializes writes."""
    wanted = sorted({norm(v) for v in vpas})
    rows = db.scalars(select(Account).where(Account.vpa.in_(wanted)).order_by(Account.id).with_for_update()).all()
    found = {a.vpa: a for a in rows}
    for v in wanted:
        if v not in found:
            raise PaymentError(f"no account for {v}")
    return found


def _recent_pays(db, payer_id: int) -> int:
    cutoff = now() - timedelta(minutes=1)
    return db.scalar(
        select(func.count(Txn.id)).where(Txn.kind == "PAY", Txn.payer_id == payer_id, Txn.created_at > cutoff)
    )


def _move(db, txn: Txn, payer: Account, payee: Account, check_funds: bool = True) -> None:
    """Double-entry transfer: one debit and one credit of the same amount."""
    if check_funds and payer.balance_paise < txn.amount_paise:
        txn.status, txn.reason = "FAILED", "insufficient balance"
        return
    payer.balance_paise -= txn.amount_paise
    payee.balance_paise += txn.amount_paise
    db.add_all([
        Entry(txn=txn, account=payer, amount_paise=-txn.amount_paise),
        Entry(txn=txn, account=payee, amount_paise=txn.amount_paise),
    ])
    txn.status = "SUCCESS"


def register(db, name: str, phone: str, pin: str, handle: str, bank: str) -> Account:
    if bank not in BANKS:
        raise PaymentError(f"unknown bank {bank}")
    if len(pin) != 4 or not pin.isdigit():
        raise PaymentError("PIN must be 4 digits")
    acc = Account(vpa=f"{handle}@{bank}".lower(), name=name, phone=phone, bank=bank, pin_hash=hash_pin(pin))
    db.add(acc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise PaymentError("that handle or phone is already registered")
    return acc


def topup(db, vpa: str, amount_paise: int) -> Txn:
    """Simulated bank credit: money arrives from the settlement account."""
    if amount_paise <= 0:
        raise PaymentError("amount must be positive")
    accts = _lock(db, vpa, SETTLEMENT)
    user, settle = accts[norm(vpa)], accts[SETTLEMENT]
    txn = Txn(kind="TOPUP", status="PENDING", payer_id=settle.id, payee_id=user.id,
              amount_paise=amount_paise, note="bank credit")
    db.add(txn)
    _move(db, txn, settle, user, check_funds=False)
    db.commit()
    return txn


def pay(db, payer_vpa: str, pin: str, payee_vpa: str, amount_paise: int, note: str = "",
        idem_key: str | None = None) -> tuple[Txn, bool]:
    """Returns the transaction and whether it is new. A retry returns the original with False."""
    accts = _lock(db, payer_vpa, payee_vpa)
    payer, payee = accts[norm(payer_vpa)], accts[norm(payee_vpa)]
    if not check_pin(pin, payer.pin_hash):
        raise PaymentError("wrong UPI PIN")
    if idem_key:
        prior = db.scalar(select(Txn).where(Txn.idem_key == idem_key))
        if prior is not None:
            if prior.payer_id != payer.id:
                raise PaymentError("that idempotency key belongs to another payer")
            return prior, False  # a retry of a request already handled: no second debit
    if payer.id == payee.id:
        raise PaymentError("you cannot pay yourself")
    if amount_paise <= 0:
        raise PaymentError("amount must be positive")
    if _recent_pays(db, payer.id) >= PAY_LIMIT_PER_MINUTE:
        raise PaymentError(f"limit reached: max {PAY_LIMIT_PER_MINUTE} payments a minute")
    txn = Txn(kind="PAY", status="PENDING", payer_id=payer.id, payee_id=payee.id,
              amount_paise=amount_paise, note=note[:60], idem_key=idem_key)
    db.add(txn)
    _move(db, txn, payer, payee)
    db.commit()
    return txn, True


def request_collect(db, requester_vpa: str, payer_vpa: str, amount_paise: int, note: str = "") -> Txn:
    if amount_paise <= 0:
        raise PaymentError("amount must be positive")
    requester, payer = find_account(db, requester_vpa), find_account(db, payer_vpa)
    if requester.id == payer.id:
        raise PaymentError("you cannot request money from yourself")
    txn = Txn(kind="COLLECT", status="PENDING", payer_id=payer.id, payee_id=requester.id,
              amount_paise=amount_paise, note=note[:60], expires_at=now() + COLLECT_TTL)
    db.add(txn)
    db.commit()
    return txn


def respond_collect(db, payer_vpa: str, pin: str, txn_id: int, approve: bool) -> Txn:
    txn = db.get(Txn, txn_id)
    if txn is None or txn.kind != "COLLECT":
        raise PaymentError("request not found")
    accts = _lock(db, payer_vpa, txn.payee.vpa)
    payer = accts[norm(payer_vpa)]
    db.refresh(txn)  # re-read under the lock: another response may have just settled it
    if txn.payer_id != payer.id:
        raise PaymentError("request not found")
    if not check_pin(pin, payer.pin_hash):
        raise PaymentError("wrong UPI PIN")
    if txn.status != "PENDING":
        raise PaymentError(f"request is already {txn.status.lower()}")
    if now() > txn.expires_at:
        txn.status = "EXPIRED"
    elif not approve:
        txn.status, txn.reason = "DECLINED", "declined by payer"
    else:
        _move(db, txn, payer, txn.payee)
    db.commit()
    return txn


def pending_collects(db, vpa: str) -> list[Txn]:
    acc = find_account(db, vpa)
    stmt = (select(Txn)
            .where(Txn.kind == "COLLECT", Txn.payer_id == acc.id, Txn.status == "PENDING", Txn.expires_at > now())
            .order_by(Txn.id.desc()))
    return list(db.scalars(stmt))


def balance(db, vpa: str) -> int:
    return find_account(db, vpa).balance_paise


def history(db, vpa: str) -> list[Txn]:
    acc = find_account(db, vpa)
    stmt = select(Txn).where((Txn.payer_id == acc.id) | (Txn.payee_id == acc.id)).order_by(Txn.id.desc())
    return list(db.scalars(stmt))


def check_ledger(db) -> list[str]:
    """Audit: money is conserved, and every balance matches its ledger entries."""
    problems = []
    total = db.scalar(select(func.coalesce(func.sum(Account.balance_paise), 0)))
    if total != 0:
        problems.append(f"balances sum to {total}, expected 0")
    for acc in db.scalars(select(Account)):
        posted = db.scalar(select(func.coalesce(func.sum(Entry.amount_paise), 0)).where(Entry.account_id == acc.id))
        if posted != acc.balance_paise:
            problems.append(f"{acc.vpa}: balance {acc.balance_paise} != ledger {posted}")
    for txn_id, net in db.execute(select(Entry.txn_id, func.sum(Entry.amount_paise)).group_by(Entry.txn_id)):
        if net != 0:
            problems.append(f"txn {txn_id} is unbalanced by {net}")
    return problems
