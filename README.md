# Salary and Bill Reminders

A small working version of the reminder product. A user adds payees (cook, cleaner,
driver, dog-walker, rent, electricity). The app makes a bill for every month, sends
reminders before the due date, and stops once the bill is marked as paid.

The design for 1 million users (scale maths, tables, APIs, scheduling, services) is in
EXPLAINER.md. This file only covers running the code.

Stack: Python 3.10 or newer, FastAPI, SQLAlchemy, SQLite. All the code and the tests are
in `main.py`.

## How to run

```
python3 -m venv .venv
source .venv/bin/activate
pip install fastapi uvicorn sqlalchemy pytest
uvicorn main:app --reload
```

Open http://127.0.0.1:8000/docs. FastAPI makes that page by itself, and you can try
every endpoint from the browser without installing anything else. Each endpoint has an
`x-user-id` field. Type any whole number there, for example 1.

When the server starts, a background thread (the scheduler) starts too. Every 60 seconds
it looks for reminders that are due and "sends" them. Sending is a mock, so it only logs
a line like `[MOCK SEND] to user 1: Reminder: pay Ramesh (cook) Rs 15,000.00 (due in 3 days, 05 Dec)`.

The data is saved in a file called `reminders.db` next to `main.py`.

Settings, all optional (environment variables):

- DATABASE_URL: where the data lives. Default is `sqlite:///./reminders.db`. A PostgreSQL URL also works.
- SCHEDULER_INTERVAL_SECONDS: how often the scheduler wakes up. Default 60.
- DISABLE_SCHEDULER: set to 1 to run only the API.

## Trying it with curl

There is no real login in this version. You say who you are with an `X-User-Id` header,
and a new id is created the first time it is used. Money is always in paise, so
Rs 15,000 is 1500000.

```
# a cook, paid Rs 15,000 on the 5th of every month
curl -X POST localhost:8000/payees -H "X-User-Id: 1" -H "Content-Type: application/json" \
  -d '{"name": "Ramesh (cook)", "category": "cook", "amount_paise": 1500000, "due_day": 5}'

# rent due on the 31st (shorter months use their last day), reminder at 10 AM
curl -X POST localhost:8000/payees -H "X-User-Id: 1" -H "Content-Type: application/json" \
  -d '{"name": "Flat rent", "category": "rent", "amount_paise": 4500000, "due_day": 31, "remind_hour": 10}'

# everything due in the next 30 days
curl "localhost:8000/upcoming?days=30" -H "X-User-Id: 1"

# mark a bill as paid (use an occurrence_id from /upcoming)
curl -X POST localhost:8000/occurrences/1/pay -H "X-User-Id: 1"

# remind me again in 2 hours
curl -X POST localhost:8000/occurrences/2/snooze -H "X-User-Id: 1" -H "Content-Type: application/json" -d '{"hours": 2}'
```

Endpoints: `POST /payees`, `GET /payees`, `GET /payees/{id}`, `PATCH /payees/{id}`,
`DELETE /payees/{id}`, `GET /upcoming`, `POST /occurrences/{id}/pay`,
`POST /occurrences/{id}/snooze`, `GET /health`. Times in responses are UTC.

Every error has the same shape, whatever went wrong:

```
{"code": "VALIDATION_ERROR", "message": "Input should be greater than 0", "field": "amount_paise"}
```

## How to test

```
pytest main.py
```

The tests are at the bottom of `main.py`.

- test_due_day_31_uses_last_day_of_short_months: a payee due on the 31st gets the 30th in
  April and the 28th or 29th in February.
- test_no_duplicate_reminders: making bills twice, or running the scheduler twice, never
  creates or sends anything twice.
- test_paid_bill_stops_reminders: once a bill is paid, its remaining reminders are skipped.
- test_failed_send_is_retried_then_marked_failed: a failing send is tried 3 times and then
  marked failed. A send that works on the third try is marked sent. This one is an extra,
  the assignment asked for three.

## Design decisions

- A reminder is a row in a table, not a timer. Each row has a send time. Once a minute the
  scheduler asks "which pending rows are due?". Rows survive restarts and are easy to look
  at, and 18 million timers would not.
- Payee, occurrence and notification are three tables. The payee is the rule (cook,
  Rs 15,000, the 5th). The occurrence is one month's bill. The notification is one
  reminder for that bill. This gives paid history for each month.
- The database refuses duplicates. A payee can have only one bill per month, and a bill
  only one reminder at a given time. Even a bug in my code cannot create a duplicate.
- The scheduler checks again right before sending whether the bill is paid, so a payment
  made a second ago still stops the reminder.
- Money is stored in paise as whole numbers, so there are no rounding errors.
- Deletes are soft. A deleted payee keeps its row and its history.
- Times are stored in UTC. India time (a fixed +5:30) is only used to decide which
  calendar day it is for the user.
- Functions take `now` as an argument instead of reading the clock, so the tests can
  pretend it is any date.

## Limits

No real login, one timezone, one scheduler process, SQLite instead of PostgreSQL. The
full list, and what I would change at 1 million users, is in section 9 of EXPLAINER.md.
