"""Salary and bill reminders: a small working version (Python + FastAPI + SQLite).

Run the server:   uvicorn main:app --reload      then open http://127.0.0.1:8000/docs
Run the tests:    pytest main.py

Everything is in this one file, in this order:
  1. Time helpers          5. Mock sender
  2. Database and tables   6. Business logic
  3. Error format          7. The scheduler
  4. Input checks          8. The API endpoints
                           9. Tests
"""

import calendar
import logging
import os
import threading
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import ForeignKey, Index, String, UniqueConstraint, create_engine, event, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, selectinload, sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("reminders")


# =============================================================================
# 1. Time helpers
#
# Rule used everywhere: we STORE times in UTC (one clock for the whole world, so
# servers in different places never disagree). We only think in Indian time (IST)
# when we decide "which calendar day is it for the user?".
# =============================================================================

# India has no daylight saving, so a fixed +5:30 offset is enough for this demo.
# For users in many countries I would store a timezone name per user instead.
IST = timezone(timedelta(hours=5, minutes=30))


def utcnow() -> datetime:
    """Current UTC time without tzinfo ("naive").

    SQLite does not keep timezone info, so every stored datetime is naive and always
    UTC. That way two datetimes can always be compared safely.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_ist_date(utc_time: datetime) -> date:
    """Which calendar day is it in India at this UTC moment?"""
    return utc_time.replace(tzinfo=timezone.utc).astimezone(IST).date()


def due_date_for(year: int, month: int, due_day: int) -> date:
    """The real due date in a given month.

    If the user says "due on the 31st" but the month has only 30 days (or 28/29 in
    February), we use the LAST day of that month instead of crashing.
    """
    last_day_of_month = calendar.monthrange(year, month)[1]
    return date(year, month, min(due_day, last_day_of_month))


def reminder_time_utc(due: date, days_before: int, hour: int) -> datetime:
    """When (UTC) should the reminder go out?

    Example: due 5 Dec, 3 days before, hour 9 -> 2 Dec 9:00 AM IST -> 2 Dec 03:30 UTC.
    """
    local_day = due - timedelta(days=days_before)
    local_time = datetime.combine(local_day, time(hour=hour), tzinfo=IST)
    return local_time.astimezone(timezone.utc).replace(tzinfo=None)


# =============================================================================
# 2. Database and tables
#
# SQLite keeps this easy to run (one file, nothing to install). The same code works
# on PostgreSQL by changing DATABASE_URL, which is what I would use in production.
#
#   payee        = "the cook", "the rent"           (set up once)
#   occurrence   = "the cook, for December 2026"    (one bill for one month)
#   notification = "remind about it on 2 Dec 9 AM"  (one reminder for one bill)
# =============================================================================
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./reminders.db")

# The API and the scheduler thread both use SQLite, and by default SQLite refuses to be
# used from another thread. Each request/tick gets its own session, so this is safe.
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})

if DATABASE_URL.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def turn_on_foreign_keys(dbapi_connection, _record):
        # SQLite ignores foreign keys unless you ask for them on every connection.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db():
    """FastAPI dependency: each request gets its own session and it is closed after."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Status values as constants so we never mistype a string.
OCC_PENDING, OCC_PAID = "pending", "paid"
N_PENDING = "pending"  # waiting for its send time
N_SENT = "sent"
N_FAILED = "failed"  # we tried 3 times and gave up
N_SKIPPED = "skipped"  # bill was paid (or payee deleted) before we sent it


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Payee(Base):
    __tablename__ = "payees"
    # "This user's payees that are not deleted" is the most common question.
    __table_args__ = (Index("ix_payees_user_deleted", "user_id", "deleted_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(20))
    # Money is a whole number of paise (Rs 15,000 = 1_500_000). Never a float.
    amount_paise: Mapped[int]
    due_day: Mapped[int]  # 1 to 31
    remind_hour: Mapped[int] = mapped_column(default=9)  # hour of the day in IST
    deleted_at: Mapped[datetime | None]  # soft delete: filled in instead of removing the row
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class Occurrence(Base):
    __tablename__ = "occurrences"
    __table_args__ = (
        # The database itself refuses a second bill for the same payee and month.
        UniqueConstraint("payee_id", "period", name="uq_occurrence_payee_period"),
        # Powers /upcoming: "this user's unpaid bills, soonest first".
        Index("ix_occurrences_user_status_due", "user_id", "status", "due_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    payee_id: Mapped[int] = mapped_column(ForeignKey("payees.id"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))  # copied from the payee, saves a join
    period: Mapped[str] = mapped_column(String(7))  # "2026-12"
    due_date: Mapped[date]
    # Copied from the payee when the bill is made, so editing the payee later never
    # rewrites a bill that is already paid.
    amount_paise: Mapped[int]
    status: Mapped[str] = mapped_column(String(10), default=OCC_PENDING)
    paid_at: Mapped[datetime | None]
    snoozed_until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    payee: Mapped["Payee"] = relationship()


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        # Same bill + same send time can exist only once -> no duplicate reminders.
        UniqueConstraint("occurrence_id", "send_at", name="uq_notification_occurrence_sendat"),
        # The scheduler's one question every minute: "pending and due now?"
        Index("ix_notifications_status_send_at", "status", "send_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    occurrence_id: Mapped[int] = mapped_column(ForeignKey("occurrences.id"))
    send_at: Mapped[datetime]  # UTC
    status: Mapped[str] = mapped_column(String(10), default=N_PENDING)
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    occurrence: Mapped["Occurrence"] = relationship()


# =============================================================================
# 3. One error format for the whole API:  {"code": ..., "message": ..., "field": ...}
# =============================================================================
class AppError(Exception):
    """Raise this anywhere in our code to send a clean error to the user."""

    def __init__(self, status_code: int, code: str, message: str, field: str | None = None):
        self.status_code, self.code, self.message, self.field = status_code, code, message, field


def error_response(status_code: int, code: str, message: str, field: str | None = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, "message": message, "field": field})


def field_name(location: tuple) -> str | None:
    """Pydantic says where the problem is, e.g. ("body", "amount_paise"). Pick the field name."""
    names = [part for part in location if isinstance(part, str) and part not in ("body", "query", "path", "header")]
    return names[-1] if names else None


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError):
        return error_response(exc.status_code, exc.code, exc.message, exc.field)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        first = exc.errors()[0]  # report only the first problem, to keep the message simple
        return error_response(422, "VALIDATION_ERROR", first["msg"].removeprefix("Value error, "), field_name(first["loc"]))

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException):
        codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        return error_response(exc.status_code, codes.get(exc.status_code, "HTTP_ERROR"), str(exc.detail))

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception):
        # A bug on our side. Log the details for us, show the user nothing scary.
        log.exception("Unexpected error on %s %s", request.method, request.url.path)
        return error_response(500, "INTERNAL_ERROR", "Something went wrong on our side. Please try again.")


# =============================================================================
# 4. Input checks. Pydantic checks every incoming value for us: a wrong value gets a
#    422 before any of our own code runs.
# =============================================================================
MAX_AMOUNT_PAISE = 1_000_000_000  # Rs 1 crore, so a typo with an extra zero is caught


class Category(str, Enum):
    cook = "cook"
    cleaner = "cleaner"
    driver = "driver"
    dog_walker = "dog_walker"
    rent = "rent"
    electricity = "electricity"
    other = "other"


class PayeeCreate(BaseModel):
    # Trim spaces around text. extra="forbid" rejects fields we do not know, so a typo
    # like "amout_paise" is caught instead of silently ignored.
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    category: Category
    amount_paise: int = Field(gt=0, le=MAX_AMOUNT_PAISE)
    due_day: int = Field(ge=1, le=31)
    remind_hour: int = Field(default=9, ge=0, le=23)  # hour of the day in IST


class PayeeUpdate(BaseModel):
    """Partial update: send only the fields you want to change."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: Category | None = None
    amount_paise: int | None = Field(default=None, gt=0, le=MAX_AMOUNT_PAISE)
    due_day: int | None = Field(default=None, ge=1, le=31)
    remind_hour: int | None = Field(default=None, ge=0, le=23)

    @model_validator(mode="after")
    def at_least_one_field(self):
        if all(v is None for v in (self.name, self.category, self.amount_paise, self.due_day, self.remind_hour)):
            raise ValueError("Send at least one field to update")
        return self


class SnoozeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hours: int = Field(ge=1, le=72)


class PayeeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    category: str
    amount_paise: int
    due_day: int
    remind_hour: int
    created_at: datetime
    updated_at: datetime


class PayeeList(BaseModel):
    items: list[PayeeOut]
    total: int
    limit: int
    offset: int


class OccurrenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    payee_id: int
    period: str
    due_date: date
    amount_paise: int
    status: str
    paid_at: datetime | None
    snoozed_until: datetime | None


class UpcomingItem(BaseModel):
    occurrence_id: int
    payee_id: int
    payee_name: str
    category: str
    amount_paise: int
    due_date: date
    days_left: int  # negative means overdue
    snoozed_until: datetime | None


# =============================================================================
# 5. Sending a reminder
#
# In real life this calls a push service (with SMS as backup). Here it is a mock that
# just logs the message, so everything can run and be tested on a laptop. The scheduler
# only needs "something with a send() method", so swapping in a real sender later
# changes nothing else.
# =============================================================================
class SendError(Exception):
    """The reminder could not be delivered (push provider down, bad token, ...)."""


class MockSender:
    def __init__(self, fail_first_n: int = 0):
        self.fail_first_n = fail_first_n  # lets tests pretend the provider is down for N tries
        self.calls = 0
        self.sent: list[tuple[int, str]] = []  # what was "delivered", for tests to check

    def send(self, user_id: int, message: str) -> None:
        self.calls += 1
        if self.calls <= self.fail_first_n:
            raise SendError("mock failure: push provider not reachable")
        self.sent.append((user_id, message))
        log.info("[MOCK SEND] to user %s: %s", user_id, message)


# =============================================================================
# 6. Business logic: making monthly bills, paying them, snoozing them.
#
# Almost every function takes `now` as an argument instead of reading the clock, so the
# tests can pretend it is any date they like.
# =============================================================================
REMINDER_DAYS_BEFORE = (3, 1, 0)  # remind 3 days before, 1 day before, and on the due day


def create_occurrence(db: Session, payee: Payee, year: int, month: int, now: datetime) -> Occurrence | None:
    """Make the bill for one payee and one month, plus its reminders.

    Returns the new bill, or None if none was needed. Safe to call again and again: it
    never creates the same bill twice.
    """
    period = f"{year}-{month:02d}"
    due = due_date_for(year, month, payee.due_day)

    if due < to_ist_date(now):
        return None  # that date has already passed, no point making a bill for it

    exists = db.scalar(select(Occurrence.id).where(Occurrence.payee_id == payee.id, Occurrence.period == period))
    if exists:
        return None  # already made earlier (maybe even paid)

    occurrence = Occurrence(
        payee_id=payee.id, user_id=payee.user_id, period=period, due_date=due,
        amount_paise=payee.amount_paise, status=OCC_PENDING,
    )
    db.add(occurrence)
    db.flush()  # gives the new row its id, which the reminders need

    for days_before in REMINDER_DAYS_BEFORE:
        send_at = reminder_time_utc(due, days_before, payee.remind_hour)
        if send_at < now:
            continue  # that moment has passed. A late "3 days before" would look silly.
        db.add(Notification(occurrence_id=occurrence.id, send_at=send_at))
    return occurrence


def generate_for_payee(db: Session, payee: Payee, now: datetime) -> int:
    """Make this month's and next month's bills for one payee. Returns how many were new.

    We always keep next month ready too, so the "3 days before" reminder of a bill due on
    the 1st can still be created before the month ends.
    """
    today = to_ist_date(now)
    next_year, next_month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    created = 0
    for year, month in ((today.year, today.month), (next_year, next_month)):
        if create_occurrence(db, payee, year, month, now):
            created += 1
    return created


def generate_for_all_payees(db: Session, now: datetime) -> int:
    """The nightly job: make sure every active payee has its bills ready.

    One payee per commit, so a problem with one never throws away the rest. (At a million
    users I would do this in chunks of a few thousand payees.)
    """
    total = 0
    for payee_id in db.scalars(select(Payee.id).where(Payee.deleted_at.is_(None))).all():
        try:
            total += generate_for_payee(db, db.get(Payee, payee_id), now)
            db.commit()
        except IntegrityError:
            # Someone else created the same bill at the same moment. The database refused
            # the duplicate, which is exactly what we want.
            db.rollback()
    return total


def mark_paid(db: Session, occurrence: Occurrence, now: datetime) -> Occurrence:
    """The user says "I paid this". Stop all its pending reminders."""
    if occurrence.status == OCC_PAID:
        return occurrence  # idempotent: pressing "paid" twice is the same as pressing it once
    occurrence.status = OCC_PAID
    occurrence.paid_at = now
    db.execute(
        update(Notification)
        .where(Notification.occurrence_id == occurrence.id, Notification.status == N_PENDING)
        .values(status=N_SKIPPED)
    )
    return occurrence


def snooze(db: Session, occurrence: Occurrence, hours: int, now: datetime) -> Occurrence:
    """"Remind me again in N hours": add one extra reminder."""
    if occurrence.status == OCC_PAID:
        raise AppError(409, "ALREADY_PAID", "This bill is already paid, so it cannot be snoozed.")
    # Drop the seconds so pressing snooze twice in the same minute is just one reminder.
    send_at = (now + timedelta(hours=hours)).replace(second=0, microsecond=0)
    already = db.scalar(select(Notification.id).where(Notification.occurrence_id == occurrence.id, Notification.send_at == send_at))
    if not already:
        db.add(Notification(occurrence_id=occurrence.id, send_at=send_at))
    occurrence.snoozed_until = send_at
    return occurrence


def format_rupees(paise: int) -> str:
    # Plain integer maths, no floats, so Rs 15,000.10 never turns into 15000.099999.
    return f"Rs {paise // 100:,}.{paise % 100:02d}"


def build_message(occurrence: Occurrence, payee: Payee, now: datetime) -> str:
    days_left = (occurrence.due_date - to_ist_date(now)).days
    if days_left > 1:
        when = f"due in {days_left} days"
    elif days_left == 1:
        when = "due tomorrow"
    elif days_left == 0:
        when = "due today"
    else:
        when = f"overdue by {-days_left} days"
    return f"Reminder: pay {payee.name} {format_rupees(occurrence.amount_paise)} ({when}, {occurrence.due_date:%d %b})"


# =============================================================================
# 7. The scheduler: wakes up every minute and sends whatever is due.
#
# There is NO timer per reminder. Every reminder is a row in the notifications table with
# a send_at time. Once a minute we ask one question: "which pending rows have
# send_at <= now?", and send those.
# =============================================================================
MAX_ATTEMPTS = 3  # try 3 times in total, then give up
BATCH_SIZE = 500  # how many reminders one run handles at most
INTERVAL_SECONDS = int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "60"))


def process_due_notifications(db: Session, now: datetime, sender, batch_size: int = BATCH_SIZE) -> Counter:
    """Find reminders that are due and send them. Returns counts like {"sent": 3, "skipped": 1}."""
    result: Counter = Counter()

    # Uses the (status, send_at) index, so this stays fast even with millions of old rows.
    due_notifications = db.scalars(
        select(Notification)
        .options(selectinload(Notification.occurrence).selectinload(Occurrence.payee))
        .where(Notification.status == N_PENDING, Notification.send_at <= now)
        .order_by(Notification.send_at, Notification.id)
        .limit(batch_size)
    ).all()

    for notification in due_notifications:
        occurrence = notification.occurrence
        payee = occurrence.payee

        # Check AGAIN right before sending. The user may have paid (or deleted the payee)
        # after this reminder was created, even a second ago.
        if occurrence.status == OCC_PAID or payee.deleted_at is not None:
            notification.status = N_SKIPPED
            result["skipped"] += 1
            db.commit()
            continue

        notification.attempts += 1
        try:
            sender.send(occurrence.user_id, build_message(occurrence, payee, now))
        except SendError as error:
            notification.last_error = str(error)[:300]
            if notification.attempts >= MAX_ATTEMPTS:
                notification.status = N_FAILED
                result["failed"] += 1
                log.error("[ALERT] gave up on notification %s after %s tries: %s", notification.id, notification.attempts, error)
            else:
                # Stays "pending". The next run (one minute later) simply tries again.
                result["retry"] += 1
                log.warning("Send failed for notification %s (try %s of %s): %s", notification.id, notification.attempts, MAX_ATTEMPTS, error)
        else:
            notification.status = N_SENT
            notification.sent_at = now
            result["sent"] += 1

        # One commit per reminder: if the server dies half way, the ones already sent are
        # already saved as "sent".
        db.commit()

    return result


def run_scheduler_loop(stop_event: threading.Event, sender, interval_seconds: int = INTERVAL_SECONDS) -> None:
    """Runs forever in a background thread, until stop_event is set."""
    log.info("Scheduler started, checking every %s seconds", interval_seconds)
    last_generated_on = None

    while not stop_event.is_set():
        try:
            now = utcnow()
            with SessionLocal() as db:
                # Once a day (and once at startup) make sure bills exist for this month and the next.
                today = to_ist_date(now)
                if last_generated_on != today:
                    created = generate_for_all_payees(db, now)
                    last_generated_on = today
                    log.info("Daily check done: %s new bills created", created)

                result = process_due_notifications(db, now, sender)
                if result:
                    log.info("Run done: %s", dict(result))
        except Exception:
            # One bad run must never kill the scheduler. Log it and try again next time.
            log.exception("Scheduler run failed, will try again next interval")

        stop_event.wait(interval_seconds)

    log.info("Scheduler stopped")


# =============================================================================
# 8. The API
# =============================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(engine)  # create the tables if they do not exist yet
    stop_event = threading.Event()
    scheduler_thread = None
    if os.getenv("DISABLE_SCHEDULER") != "1":
        scheduler_thread = threading.Thread(
            target=run_scheduler_loop, args=(stop_event, MockSender()), name="scheduler", daemon=True
        )
        scheduler_thread.start()
    yield
    stop_event.set()
    if scheduler_thread:
        scheduler_thread.join(timeout=5)


app = FastAPI(title="Salary and Bill Reminders", lifespan=lifespan)
register_error_handlers(app)


def current_user(x_user_id: str | None = Header(default=None), db: Session = Depends(get_db)) -> User:
    """Stand-in for real login: the caller sends their user id in a header.

    DEMO ONLY. In production this would read a signed login token (JWT), and the user id
    would come from inside the token so nobody can pretend to be someone else. The first
    time we see an id we create that user, so the demo needs no signup step.
    """
    if x_user_id is None:
        raise AppError(401, "UNAUTHORIZED", "Send your user id in the X-User-Id header.", "X-User-Id")
    try:
        user_id = int(x_user_id)
    except ValueError:
        user_id = 0
    if not 1 <= user_id <= 2_147_483_647:
        raise AppError(401, "UNAUTHORIZED", "X-User-Id must be a positive whole number.", "X-User-Id")

    user = db.get(User, user_id)
    if user is None:
        user = User(id=user_id)
        db.add(user)
        db.commit()
    return user


def get_payee_or_404(db: Session, user: User, payee_id: int) -> Payee:
    # Filtering by user_id means you can never touch someone else's payee. We answer 404
    # (not 403) so nobody can even learn that the id exists.
    payee = db.scalar(select(Payee).where(Payee.id == payee_id, Payee.user_id == user.id, Payee.deleted_at.is_(None)))
    if payee is None:
        raise AppError(404, "PAYEE_NOT_FOUND", "Payee not found.", "payee_id")
    return payee


def get_occurrence_or_404(db: Session, user: User, occurrence_id: int) -> Occurrence:
    occurrence = db.scalar(select(Occurrence).where(Occurrence.id == occurrence_id, Occurrence.user_id == user.id))
    if occurrence is None:
        raise AppError(404, "OCCURRENCE_NOT_FOUND", "Bill not found.", "occurrence_id")
    return occurrence


def ensure_not_duplicate(db: Session, user_id: int, name: str, category: str, ignore_id: int | None = None) -> None:
    query = select(Payee.id).where(
        Payee.user_id == user_id, Payee.deleted_at.is_(None), func.lower(Payee.name) == name.lower(), Payee.category == category
    )
    if ignore_id is not None:
        query = query.where(Payee.id != ignore_id)
    if db.scalar(query) is not None:
        raise AppError(409, "DUPLICATE_PAYEE", f"You already have a {category} named '{name}'.", "name")


# ---- Payees: Create, Read, Update, Delete ------------------------------------
@app.post("/payees", response_model=PayeeOut, status_code=201)
def create_payee(body: PayeeCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    data = body.model_dump(mode="json")  # mode="json" turns the Category enum into a plain string
    ensure_not_duplicate(db, user.id, data["name"], data["category"])
    payee = Payee(user_id=user.id, **data)
    db.add(payee)
    db.flush()
    generate_for_payee(db, payee, utcnow())  # make this month's and next month's bills right away
    db.commit()
    return payee


@app.get("/payees", response_model=PayeeList)
def list_payees(
    category: Category | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    conditions = [Payee.user_id == user.id, Payee.deleted_at.is_(None)]
    if category is not None:
        conditions.append(Payee.category == category.value)
    total = db.scalar(select(func.count()).select_from(Payee).where(*conditions))
    items = db.scalars(select(Payee).where(*conditions).order_by(Payee.id).limit(limit).offset(offset)).all()
    return PayeeList(items=items, total=total, limit=limit, offset=offset)


@app.get("/payees/{payee_id}", response_model=PayeeOut)
def get_payee(payee_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return get_payee_or_404(db, user, payee_id)


@app.patch("/payees/{payee_id}", response_model=PayeeOut)
def update_payee(payee_id: int, body: PayeeUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    payee = get_payee_or_404(db, user, payee_id)
    changes = {k: v for k, v in body.model_dump(mode="json", exclude_unset=True).items() if v is not None}

    if "name" in changes or "category" in changes:
        ensure_not_duplicate(db, user.id, changes.get("name", payee.name), changes.get("category", payee.category), ignore_id=payee.id)
    for key, value in changes.items():
        setattr(payee, key, value)

    # A new amount applies to bills that are still unpaid. Paid bills are history and never
    # change. (A new due_day or remind_hour applies from next month's bill.)
    if "amount_paise" in changes:
        db.execute(
            update(Occurrence).where(Occurrence.payee_id == payee.id, Occurrence.status == OCC_PENDING).values(amount_paise=payee.amount_paise)
        )
    db.commit()
    return payee


@app.delete("/payees/{payee_id}", status_code=204)
def delete_payee(payee_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    payee = get_payee_or_404(db, user, payee_id)
    payee.deleted_at = utcnow()  # soft delete: keep the row and the bill history, just mark it deleted
    bill_ids = select(Occurrence.id).where(Occurrence.payee_id == payee.id)
    db.execute(  # cancel reminders that have not gone out yet
        update(Notification).where(Notification.occurrence_id.in_(bill_ids), Notification.status == N_PENDING).values(status=N_SKIPPED)
    )
    db.commit()
    return Response(status_code=204)


# ---- Bills (occurrences) ------------------------------------------------------
@app.get("/upcoming", response_model=list[UpcomingItem])
def upcoming(days: int = Query(30, ge=1, le=90), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Unpaid bills due within the next N days, plus any that are already overdue."""
    today = to_ist_date(utcnow())
    rows = db.execute(
        select(Occurrence, Payee)
        .join(Payee, Payee.id == Occurrence.payee_id)
        .where(
            Occurrence.user_id == user.id,
            Occurrence.status == OCC_PENDING,
            Occurrence.due_date <= today + timedelta(days=days),
            Payee.deleted_at.is_(None),
        )
        .order_by(Occurrence.due_date, Occurrence.id)
    ).all()
    return [
        UpcomingItem(
            occurrence_id=o.id, payee_id=p.id, payee_name=p.name, category=p.category, amount_paise=o.amount_paise,
            due_date=o.due_date, days_left=(o.due_date - today).days, snoozed_until=o.snoozed_until,
        )
        for o, p in rows
    ]


@app.post("/occurrences/{occurrence_id}/pay", response_model=OccurrenceOut)
def pay_occurrence(occurrence_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    occurrence = get_occurrence_or_404(db, user, occurrence_id)
    mark_paid(db, occurrence, utcnow())
    db.commit()
    return occurrence


@app.post("/occurrences/{occurrence_id}/snooze", response_model=OccurrenceOut)
def snooze_occurrence(occurrence_id: int, body: SnoozeRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    occurrence = get_occurrence_or_404(db, user, occurrence_id)
    snooze(db, occurrence, body.hours, utcnow())
    db.commit()
    return occurrence


@app.get("/health")
def health():
    """For a load balancer or uptime monitor to check the server is alive."""
    return {"status": "ok"}


# =============================================================================
# 9. Tests  (run with:  pytest main.py)
#
# All times are UTC. 9:00 AM IST is 03:30 UTC, so a reminder set for "9 AM on the 17th"
# is stored as "17th, 03:30". Each test uses a fresh, empty, in-memory database.
# =============================================================================
def _new_db() -> Session:
    test_engine = create_engine("sqlite://")
    Base.metadata.create_all(test_engine)
    return Session(test_engine)


def _make_payee(db: Session, due_day: int = 20) -> Payee:
    db.add(User(id=1))
    db.flush()
    payee = Payee(user_id=1, name="Ramesh (cook)", category="cook", amount_paise=1_500_000, due_day=due_day, remind_hour=9)
    db.add(payee)
    db.commit()
    return payee


def _occurrences(db: Session):
    return db.scalars(select(Occurrence).order_by(Occurrence.due_date)).all()


def _notifications(db: Session):
    return db.scalars(select(Notification).order_by(Notification.send_at)).all()


def test_due_day_31_uses_last_day_of_short_months():
    # The plain date maths:
    assert due_date_for(2026, 4, 31) == date(2026, 4, 30)  # April has 30 days
    assert due_date_for(2026, 2, 31) == date(2026, 2, 28)  # February, normal year
    assert due_date_for(2028, 2, 31) == date(2028, 2, 29)  # February, leap year
    assert due_date_for(2026, 5, 31) == date(2026, 5, 31)  # a 31-day month keeps the 31st

    # And the real flow: on 1 April a "31st" payee gets bills for April and May.
    db = _new_db()
    generate_for_payee(db, _make_payee(db, due_day=31), now=datetime(2026, 4, 1, 0, 0))
    db.commit()
    assert [o.due_date for o in _occurrences(db)] == [date(2026, 4, 30), date(2026, 5, 31)]


def test_no_duplicate_reminders():
    db = _new_db()
    payee = _make_payee(db, due_day=20)
    now = datetime(2026, 12, 1, 0, 0)

    generate_for_payee(db, payee, now)
    db.commit()
    generate_for_payee(db, payee, now)  # same payee again
    db.commit()
    generate_for_all_payees(db, now)  # and the nightly job too

    assert len(_occurrences(db)) == 2  # December and January, not more
    assert len(_notifications(db)) == 6  # 3 reminders each

    # Even if our code had a bug, the database refuses a duplicate row.
    existing = _notifications(db)[0]
    db.add(Notification(occurrence_id=existing.occurrence_id, send_at=existing.send_at))
    try:
        db.commit()
        assert False, "the database should have refused the duplicate reminder"
    except IntegrityError:
        db.rollback()

    # The scheduler running twice must not send twice.
    sender = MockSender()
    after_all_december_reminders = datetime(2026, 12, 20, 12, 0)
    process_due_notifications(db, after_all_december_reminders, sender)
    process_due_notifications(db, after_all_december_reminders, sender)
    assert len(sender.sent) == 3  # 17th, 19th and 20th Dec reminders, each exactly once


def test_paid_bill_stops_reminders():
    db = _new_db()
    generate_for_payee(db, _make_payee(db, due_day=20), datetime(2026, 12, 1, 0, 0))
    db.commit()
    december, january = _occurrences(db)
    sender = MockSender()

    process_due_notifications(db, datetime(2026, 12, 17, 6, 0), sender)  # 17 Dec: first reminder goes out
    assert len(sender.sent) == 1

    mark_paid(db, december, datetime(2026, 12, 18, 6, 0))  # 18 Dec: the user pays
    db.commit()
    process_due_notifications(db, datetime(2026, 12, 21, 0, 0), sender)
    assert len(sender.sent) == 1  # nothing more for December
    assert {n.status for n in _notifications(db) if n.occurrence_id == december.id} == {"sent", "skipped"}

    # Safety net: even if the payment arrived at the very same moment and nobody cancelled
    # the reminders, the scheduler checks again before sending.
    january.status = "paid"
    db.commit()
    process_due_notifications(db, datetime(2027, 1, 21, 0, 0), sender)
    assert len(sender.sent) == 1
    assert {n.status for n in _notifications(db) if n.occurrence_id == january.id} == {"skipped"}


def test_failed_send_is_retried_then_marked_failed():
    # fail_first_n=2: fails twice, works on the 3rd try. fail_first_n=100: never works.
    for fail_first_n, final_status, delivered in ((2, "sent", 1), (100, "failed", 0)):
        db = _new_db()
        generate_for_payee(db, _make_payee(db, due_day=20), datetime(2026, 12, 1, 0, 0))
        db.commit()
        sender = MockSender(fail_first_n=fail_first_n)

        for minute in range(5):  # the scheduler runs once a minute
            process_due_notifications(db, datetime(2026, 12, 17, 6, minute), sender)

        first_reminder = _notifications(db)[0]
        assert first_reminder.status == final_status
        assert first_reminder.attempts == 3  # never more than 3 tries
        assert len(sender.sent) == delivered
