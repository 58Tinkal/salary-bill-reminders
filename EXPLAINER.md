# Salary and Bill Reminders at 1 Million Users

This is my design for the reminder product, plus a small working version in Python
(`main.py`, see README.md). Wherever I made a choice I wrote why I chose it and what
else I could have used. Numbers marked as assumptions are my own guesses.

## 1. The problem

People pay a handful of people and bills every month: cook, cleaner, driver,
dog-walker, rent and electricity. Each has its own amount and its own due day, and it is
easy to forget one. The user adds these once. The app reminds them before each due date,
every month, and stops as soon as they mark the bill as paid.

Create, edit and delete are the easy part. The hard part is sending the right reminder at
the right time to a million people, never twice, and never after the bill is paid.

## 2. Scale estimate

Assumptions:

- 1,000,000 users
- 6 payees per user (the six kinds in the question; I assume everyone has all six)
- 3 reminders per bill: 3 days before, 1 day before, and on the due day
- reminders go out at 9 AM by default
- half of all bills are due on the 1st or the 5th (25% each), because salaries and rent
  are usually paid at the start of the month

The maths, step by step:

1. Bills per month: 1,000,000 x 6 = 6,000,000
2. Reminders per month: 6,000,000 x 3 = 18,000,000
3. Reminders per day on average: 18,000,000 / 30 = 600,000
4. Reminders per second on average: 600,000 / 86,400 = about 7

Seven a second is nothing, so on average this is easy. The problem is that the load is not
average:

5. Bills due on the 1st: 25% of 6,000,000 = 1,500,000
6. Their due-day reminders all want to go out at 9 AM on the 1st.
7. All of them in one minute would be 1,500,000 / 60 = 25,000 per second, which is about
   3,600 times the average.
8. If I spread them over 15 minutes (nobody notices a 15 minute gap) it is
   1,500,000 / 900 = about 1,700 per second. That is still around 240 times the average.
9. The 3-day and 1-day reminders of other bills also land that morning, so I plan for
   about 2,500 per second. If one worker sends about 30 messages a second, that is roughly
   85 workers for a few minutes. After that they can be switched off.

The 1st and 5th at 9 AM is the busiest time because two things stack up. Bills bunch at
the start of the month, and 9 AM is the default hour for everyone. So a big part of the
month's reminders happen within a few minutes of each other. The system has to be built
for that peak, not for the average.

Other numbers:

- Storage: about 100 bytes per bill row and 100 bytes per reminder row. That is
  6M x 100 B + 18M x 100 B = 2.4 GB a month, about 29 GB a year, maybe 60 GB with indexes.
  One PostgreSQL server is fine. Old reminder rows can be deleted or archived after 90 days.
- App traffic: say 20% of users open the app each day and make 10 requests. That is
  2,000,000 requests a day, about 23 a second, and maybe 230 a second at the peak. Three
  small API servers cover it.

So the app traffic is easy. The reminder sending is what needs a proper design.

## 3. Database design

I would use PostgreSQL. There are four tables.

Why I chose this: the data is clearly related (user, payee, bill, reminder), I need unique
rules like "one bill per payee per month", and I need transactions. A transaction means
"do all the steps or none of them", like an ATM transfer that never takes money from you
without giving it to the other account. "Mark as paid" and "cancel its reminders" have to
happen together.

What else I could have used: MySQL (almost the same), or DynamoDB / MongoDB. Those scale
well, but it is harder to ask "which reminders are due now?" and I would lose unique rules
and transactions.

How the tables connect (PK is the primary key of a table, FK is a foreign key, a column
that points to the primary key of another table):

```mermaid
erDiagram
    users ||--o{ payees : "has many"
    payees ||--o{ occurrences : "one bill per month"
    users ||--o{ occurrences : "owns"
    occurrences ||--o{ notifications : "has many reminders"

    users {
        int id PK
        string name
        string phone
        string timezone
        string push_token
        datetime created_at
    }
    payees {
        int id PK
        int user_id FK
        string name
        string category
        int amount_paise
        int due_day
        int remind_hour
        datetime deleted_at
        datetime created_at
        datetime updated_at
    }
    occurrences {
        int id PK
        int payee_id FK
        int user_id FK
        string period "unique together with payee_id"
        date due_date
        int amount_paise
        string status
        datetime paid_at
        datetime snoozed_until
        datetime created_at
    }
    notifications {
        int id PK
        int occurrence_id FK
        datetime send_at "unique together with occurrence_id"
        string status
        int attempts
        string last_error
        datetime sent_at
        string channel
    }
```

In plain words:

- One user has many payees (users.id is the primary key, payees.user_id points to it).
- One payee has many occurrences, one for each month (occurrences.payee_id points to payees.id).
- One occurrence has many notifications, for example 3 normal reminders plus any snoozes
  (notifications.occurrence_id points to occurrences.id).
- occurrences also keeps user_id, copied from the payee. It is a shortcut so the home screen
  can find a user's bills without joining the payees table.
- Two unique rules are not visible in the picture: (payee_id, period) on occurrences and
  (occurrence_id, send_at) on notifications. They stop duplicate bills and duplicate reminders.

users
- id: primary key
- name, phone: who they are and where an SMS can go
- timezone: so "9 AM" means 9 AM for them (the prototype uses India time for everyone)
- push_token: the address of their phone for push notifications (not in the prototype)
- created_at: useful for support

payees (the rule: "the cook, Rs 15,000, due on the 5th")
- id: primary key
- user_id: who owns it
- name: for example "Ramesh (cook)"
- category: cook, cleaner, driver, dog_walker, rent, electricity or other, for icons and filters
- amount_paise: the default amount as a whole number of paise
- due_day: 1 to 31
- remind_hour: which hour of the day to remind, default 9
- deleted_at: empty normally, filled in when the user deletes it (soft delete)
- created_at, updated_at: basic history

occurrences (one bill for one month, like "the cook, December 2026")
- id: primary key
- payee_id: which payee it is for
- user_id: copied from the payee so "show this user's bills" needs no extra join
- period: "2026-12". Together with payee_id it must be unique.
- due_date: the real date after the day-31 rule
- amount_paise: copied from the payee when the bill is made
- status: pending or paid
- paid_at: when the user marked it paid
- snoozed_until: shows that a snooze is active

notifications (one reminder for one bill)
- id: primary key
- occurrence_id: which bill it is about
- send_at: when to send, in UTC. The scheduler looks at this column.
- status: pending, sent, failed, or skipped (bill paid or payee deleted)
- attempts: how many times we tried, so we do not retry forever
- last_error: why the last try failed, for debugging
- sent_at: when it was actually sent
- channel: push or sms (not in the prototype)

Why payees and occurrences are separate tables: a payee is a rule, and an occurrence is
what happens in one month. With one table I could not say "December is paid but January is
not", and I would lose the payment history.

Why I chose this: paid or unpaid per month, and history, come for free.
What else I could have used: one table with a list of paid months inside it. It looks
simpler but it is hard to query and easy to get wrong.

Why notifications are their own table: one bill has many reminders (three normal ones plus
any snoozes) and each needs its own status and retry count.

Indexes and unique rules. An index is like the index at the back of a book: you find a
topic without reading every page. In the same way a database index lets PostgreSQL find
rows without reading the whole table.

- notifications (status, send_at): every minute the scheduler asks "which reminders are
  pending and due?". With this index it reads only those rows, not 18 million.
- occurrences (user_id, status, due_date): makes the home screen (/upcoming) fast.
- payees (user_id, deleted_at): "this user's active payees".
- Unique: occurrences (payee_id, period) and notifications (occurrence_id, send_at). A
  unique rule is like a roll number in a class: the database refuses two students with the
  same one. Here it refuses a second December bill for the same cook, or a second identical
  reminder. So even if my code has a bug, the database protects me.

Why amounts are whole numbers (paise): computers cannot store many decimals exactly. In
most languages 0.1 + 0.2 gives 0.30000000000000004, and money must never do that. So
Rs 15,000.50 is stored as 1500050 paise, a plain integer, and integer maths is always
exact. The app turns it into rupees only when showing it on screen.

Why I chose this: no rounding errors, ever.
What else I could have used: the DECIMAL / NUMERIC type in PostgreSQL. It is also exact and
perfectly fine, but integers are simpler in code and in JSON.

Why deletes are soft deletes: a soft delete means I do not remove the row, I just fill in
deleted_at. It is like moving a file to the Recycle Bin instead of wiping it. The bills and
payment history of that payee stay safe, the user can undo a mistake, and nothing is left
pointing at a row that no longer exists. Every normal query adds "where deleted_at is
empty", so the user never sees it.

Why I chose this: safe, undoable, keeps history.
What else I could have used: a real DELETE (simple, but history is gone), or moving the row
to an archive table.

## 4. CRUD for a payee

Every call comes from a logged-in user, and I always check that the payee belongs to them.

Create: POST /payees with a body like
`{"name": "Ramesh (cook)", "category": "cook", "amount_paise": 1500000, "due_day": 5}`.
The server checks the values, rejects a duplicate (same name and category), saves the
payee, and right away creates this month's and next month's bills with their reminders, so
the user does not wait for a nightly job. The reply is 201 with the saved payee.

Read: GET /payees gives the user's own payees that are not deleted. It is paged
(`?limit=50&offset=0`) and can be filtered (`?category=cook`). GET /payees/12 gives one.
Asking for someone else's payee gives 404, as if it does not exist.

Update: PATCH /payees/12 with only the fields to change, for example
`{"amount_paise": 1600000}`. A new amount is also applied to bills that are still unpaid.
Paid bills never change because they are history. A new due day or reminder hour applies
from next month's bill (I kept it simple, see section 9).

Why I chose this: PATCH is for changing some fields. PUT would make the app send the whole
payee every time.
What else I could have used: PUT.

Delete: DELETE /payees/12 is a soft delete. The payee is hidden and its reminders that have
not been sent yet are marked skipped. The reply is 204 (success, nothing to send back).

About the 404: when someone asks for another user's payee I answer 404, not 403. A 403
tells a stranger "this id exists, you just cannot have it". A 404 tells them nothing.
Why I chose this: it leaks less. What else I could have used: 403, which is more "correct"
in words.

## 5. API list

| Method | URL | What it does | Logic behind it |
|--------|-----|--------------|-----------------|
| POST | /payees | Add a payee | Check the values, reject duplicates (409), save, then make this month's and next month's bills and reminders. |
| GET | /payees | List my payees | Only mine and not deleted. Paged so a reply can never be huge. Optional category filter. |
| GET | /payees/{id} | Get one payee | 404 if it is not mine or is deleted. |
| PATCH | /payees/{id} | Change some fields | Only the sent fields change. A new amount flows into unpaid bills, paid bills never change. |
| DELETE | /payees/{id} | Delete a payee | Soft delete, and cancel reminders that have not been sent. |
| GET | /upcoming?days=30 | Home screen: unpaid bills due in the next N days, plus overdue ones | Sorted by due date, with days_left (negative means overdue). Uses the occurrences index. days is 1 to 90. |
| POST | /occurrences/{id}/pay | Mark a bill as paid | Marks it paid and skips its pending reminders in the same transaction. Safe to press twice. |
| POST | /occurrences/{id}/snooze | "Remind me again in N hours" | N is 1 to 72. Adds one extra reminder. 409 if the bill is already paid. |
| GET | /health | Is the server alive? | For the load balancer and monitoring. |

Idempotent means "doing it twice has the same result as doing it once", like pressing a
lift button twice: the lift still comes once. Pay works this way, so a double tap or a
phone that retries on a bad network does no harm.

A real system would also need a login API and an API to register the phone's push token.
The prototype does not have them; it just takes a user id in a header.

## 6. Scheduling

How a reminder travels, step by step:

1. A payee is created. Straight away the server makes this month's and next month's bills.
   For each bill it makes 3 reminder rows: 3 days before, 1 day before, and on the due day,
   at the payee's reminder hour (default 9 AM India time), stored in UTC. If a reminder
   time is already in the past it is not created, because a "3 days before" reminder that
   arrives late looks silly.
2. Every night a generator job goes through the payees and makes sure next month's bills
   exist. It is safe to run many times because the unique rule on (payee, month) stops
   duplicates.
3. Every minute the scheduler wakes up and asks the database one question: "give me
   pending reminders where send_at is now or earlier, oldest first, at most 500". The
   (status, send_at) index makes this fast.
4. For each reminder it checks again: is the bill still unpaid, and is the payee still
   there? If not, the reminder is marked skipped and nothing is sent.
5. Otherwise the reminder is sent. In the full design the scheduler puts it on a queue and
   workers send it as a push notification, with SMS if the push fails.
6. On success the row becomes sent. On failure attempts goes up by one and it is tried
   again later. After 3 tries it becomes failed and an alert is raised.
7. When the user taps "paid", the bill is marked paid and its pending reminders become
   skipped, in the same transaction. Step 4 is a safety net for the rare case where the
   payment and the send happen in the same second.
8. Next month it all happens again. Nothing needs cleaning up by hand.

Why I am not creating one timer per reminder: with 18 million reminders a month, one timer
or cron job each would mean 18 million timers waiting in memory. If the server restarts or
I deploy a new version, every timer is lost. If I run two servers, both fire the same timer
and the user gets two reminders. Cancelling a timer when the bill is paid means finding it
first, which is hard, and I cannot easily look at them or fix a wrong one.

A teacher cannot set a million alarm clocks. A better way is to look at the timetable once
a minute and see what is due now. In my design the timetable is the notifications table
and "look once a minute" is the scheduler. A database row survives restarts, can be looked
at with a simple query, and can be cancelled by changing one column.

Why I chose this: simple, safe on restart, easy to see and fix.
What else I could have used: a job library (Celery Beat, APScheduler), delayed messages in
a queue (SQS can only delay up to 15 minutes), or AWS EventBridge Scheduler (one schedule
per reminder, which gets expensive at this size).

How the 9 AM rush is handled:

- Spread the load. The full design adds a small random delay of 0 to 14 minutes to each
  reminder, so 1.5 million reminders become a stream instead of a wall. Users do not
  notice. (The prototype does not do this, to keep the code small.)
- Put a queue between "find due reminders" and "send them". A queue is like the token line
  at a bank: jobs wait in order and any free cashier (worker) takes the next one. If more
  people arrive the line just gets longer. The scheduler's job is quick (find due rows, put
  them on the queue). The slow part, calling the push service, is done by workers. At 9 AM
  the queue gets long for a few minutes and the workers work it down. I add more workers
  for those minutes.
- Two workers must not take the same row. In PostgreSQL I would use
  `SELECT ... FOR UPDATE SKIP LOCKED`. When two workers ask for work at the same moment,
  each is given different rows, like two cashiers who each call a different customer.

What the prototype does: to keep it small, one background thread does the "find" and the
"send" in one function, using SQLite and a mock sender that only logs the message. The
checks are the same as the full design (is it still unpaid? retry up to 3 times). Only the
queue and the extra workers are missing.

## 7. Services used

| Service | What it does | Why I chose it | What else I could have used |
|---------|--------------|----------------|-----------------------------|
| API servers (FastAPI, 3 small ones behind a load balancer) | Handle requests from the app | Python is quick to write and easy to read. FastAPI checks the input for me and gives a free test page at /docs. The servers keep no state, so I can add more any time. | Django, Flask, Node.js with Express |
| Scheduler (one small process, same code) | Wakes up every minute, finds due reminders, puts them on the queue | It does one job only and runs apart from the API, so a busy API never delays reminders. | Celery Beat, a cron job, APScheduler |
| PostgreSQL (one main and one read copy) | Stores everything | Related data, unique rules, transactions and the right indexes. One machine is enough at about 60 GB a year. The prototype uses SQLite because it is one file with nothing to install. | MySQL, DynamoDB, MongoDB |
| Queue (Amazon SQS) | Holds reminders waiting to be sent | It is managed, so I do not run it. A spike only makes the line longer. A message that fails comes back by itself. | RabbitMQ, a Redis queue, Kafka (too big for now) |
| Workers (same code, scaled up and down) | Take a reminder from the queue, send it, update its row | Easy to add more for the 9 AM rush and remove after. | Lambda functions |
| Redis cache | Remembers the answer for /upcoming for about 60 seconds, and counts requests for rate limits | The home screen is opened most and its data rarely changes. A cache is like a notebook where you write answers you looked up recently. | Only PostgreSQL, or a cache inside each API server (not shared) |
| Push notifications (FCM for Android, APNs for iPhone) with SMS as backup | Delivers the reminder to the phone | Push is almost free and fast. SMS costs money per message, so it is only the backup. | WhatsApp Business API, email |
| Monitoring (CloudWatch or Prometheus with Grafana, Sentry for errors) | Dashboards and alerts | I want to know something is wrong before the users tell me. | Only logs, or Datadog (paid) |

At about 230 requests a second PostgreSQL alone could handle the app traffic. If I had to
cut one service it would be Redis. I only added it because the home screen is opened so
often.

I would set alerts for: the queue keeps growing, more than 1% of reminders end up failed,
the scheduler has not run for 3 minutes, and the API error rate goes up.

## 8. Validations and error handling

Checks on every request:

- Name: not empty, spaces trimmed, at most 100 characters.
- Category: one of cook, cleaner, driver, dog_walker, rent, electricity, other.
- Amount: a whole number of paise, more than 0, at most Rs 1 crore (so an extra zero is caught).
- Due day: a whole number from 1 to 31.
- Reminder hour: a whole number from 0 to 23.
- Snooze hours: 1 to 72.
- Upcoming days: 1 to 90.
- Unknown fields are rejected, so a typo like amout_paise is caught instead of ignored.
- A duplicate payee (same user, name and category) is rejected.
- A user can only touch their own payees and bills.
- An update with nothing in it is rejected.

FastAPI and Pydantic do most of these checks before my own code runs.

HTTP status codes I use:

- 200 OK: read, update, pay or snooze worked
- 201 Created: a payee was created
- 204 No Content: a payee was deleted
- 401 Unauthorized: the user id (login) is missing or wrong
- 404 Not Found: it does not exist, or it is not yours
- 409 Conflict: the request is fine but clashes with the current state (duplicate payee, or snoozing a paid bill)
- 422 Unprocessable: the values are wrong (negative amount, due day 40, bad category)
- 500 Internal Error: a bug on my side; the user sees a calm message, not the details

I use 422 for bad input because it is FastAPI's default. Many teams use 400. Either is fine
as long as the whole API is consistent.

One error format for everything:

```
{"code": "VALIDATION_ERROR", "message": "Input should be greater than 0", "field": "amount_paise"}
```

code is for the app to react to, message is a plain sentence for a person, and field says
which input was wrong (or null). Bad input, not found, conflicts and even crashes all come
back in this one shape, so the mobile app only handles one format.

What happens when things fail:

- Bad data from the user: 422, nothing is saved.
- Same payee added twice: 409.
- "Paid" tapped twice: 200 with the same result, no harm.
- Two jobs try to create the same bill: the unique rule refuses the second one and the code ignores it.
- Push fails: retry later. The prototype retries on the next minute. In production I would wait longer each time (1, 5, 15 minutes) and try SMS.
- Still failing after 3 tries: status becomes failed and an alert is raised.
- One scheduler run crashes: the error is logged and the next run starts normally, so one bad run never kills the scheduler.
- The server restarts: nothing is lost because reminders are rows in the database. Anything overdue is sent on the next run.
- A bug in my code: a 500 with a generic message. The full details only go to the logs.

## 9. Things I know are not perfect, and what I would add at 10x

Not perfect:

- There is no real login. The prototype trusts an X-User-Id header, so anyone could pretend
  to be anyone. A signed login token (JWT) is the first thing to add.
- Only one scheduler can run safely. Two copies on SQLite could send the same reminder
  twice. The fix is PostgreSQL with SKIP LOCKED and a queue (section 6).
- A crash between sending and saving "sent" can send a reminder twice. This is called
  at-least-once delivery. A push provider can drop duplicates if I give every reminder a
  unique id.
- The retry gap is fixed at one minute. It should grow (1, 5, 15 minutes).
- One timezone for everyone (India, fixed +5:30). Other countries need a timezone per user
  and daylight saving handling.
- No random delay on reminders, so the 9 AM rush is not smoothed in the prototype.
- Changing the due day or reminder hour only affects next month. This month's reminders
  keep the old time.
- If a payee is created after all its reminder times have passed (for example at 3 PM for a
  bill due today at 9 AM), no reminder is sent that month. The bill still shows on the home
  screen.
- Electricity bills change every month, but there is one default amount per payee. A new
  amount updates all unpaid bills, and there is no way to set one month only.
- Overdue bills stay on /upcoming until paid, with no limit on how far back.
- The nightly generator handles all payees in one go. At a million users it must work in chunks.
- No payment history screen, partial payments or other currencies.
- The numbers in section 2 are paper maths. I did not load test anything.
- There are only 4 small tests, and none of them go through HTTP. I tried the endpoints by
  hand with curl.

If the app grows 10 times (10 million users) I would add these. Not now, because they are a
lot of work for no benefit today:

- Split the notifications table by month (partitioning) so old months can be dropped fast.
  If one database still cannot keep up, spread users over several databases (sharding).
- Replace the queue with Kafka so reminders can be replayed and other systems can read the
  same stream.
- Split into separate services (microservices), one for bills and one for notifications,
  running on Kubernetes with autoscaling workers.
- Read replicas and a bigger cache for the home screen.
- Two push providers, so one outage does not stop reminders.
- Per-user timezones and quiet hours (no reminders at 3 AM).
- A proper load test at 10x the reminder rate before launch.

## How to explain this in an interview

Q1. Why not make a timer or cron job for each reminder?

With 18 million reminders a month that is 18 million timers. They disappear when a server
restarts, two servers would fire the same timer twice, and cancelling one is hard. So every
reminder is a row with a send time, and one job looks at the table every minute and sends
whatever is due. Rows survive restarts and are easy to look at and cancel.

Q2. What happens at 9 AM on the 1st, when everyone is reminded at once?

I worked it out: about 1.5 million reminders at the same time. Even spread over 15 minutes
that is around 240 times the normal rate. I handle it three ways. A small random delay
spreads the sends out. A queue sits between finding the due reminders and sending them, so
the spike only makes the line longer. And I add workers for those minutes and remove them
after. The database stays calm because the scheduler only reads the few rows that are due,
using an index.

Q3. How do you make sure a user never gets the same reminder twice, or one after paying?

Two layers. For duplicates, the database has unique rules (one bill per payee per month,
one reminder per bill per time), so even a bug in my code cannot create two. For payments,
"mark paid" cancels the pending reminders in the same transaction, and the scheduler also
checks "is it still unpaid?" right before sending, in case the payment lands in the same
second. One gap I know about is a crash between sending and saving, which can send one
reminder twice. I would fix it by giving each reminder a unique id that the push provider
uses to drop duplicates.

Q4. What if the push service is down?

Each failed send adds 1 to attempts and is tried again later, up to 3 times. In production I
would wait longer between tries and fall back to SMS. After 3 failures the reminder is
marked failed, an alert is raised, and it is visible in monitoring. Because reminders are
stored in the database, nothing is lost while the provider is down.

Q5. If you had one more week, what would you fix first?

First real login, because the user id header is unsafe. Second, move to PostgreSQL, run two
schedulers with SKIP LOCKED, and add a queue, so it is safe to scale. Third, per-user
timezones and a growing retry delay. Fourth, a load test of the 9 AM rush, to replace my
paper numbers with real ones. The first two are about safety and correctness, and the last
two are about polish and proof, so I would do them in that order.
