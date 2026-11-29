![An RER B train on the line south of Paris](docs/images/banner.jpg)

# Belate

[![CI](https://github.com/lucasfreirec/belate/actions/workflows/ci.yml/badge.svg)](https://github.com/lucasfreirec/belate/actions/workflows/ci.yml)

How late is the RER B, really? Belate records every train of Paris's RER B line from
real-time data, around the clock, and shows its punctuality by branch, station and hour,
where trains lose time, how many are cancelled, and alerts you when your commute is
disrupted.

**Live: [belate.dev](https://belate.dev)**, collecting since 28 November 2026. API
documentation at [belate.dev/api/docs](https://belate.dev/api/docs).

Built with Python (FastAPI, Celery, SQLAlchemy), PostgreSQL, Redis, React and TypeScript.
Packaged in Docker, with Kubernetes manifests (k3s) and a GitHub Actions release pipeline,
and monitored with Prometheus and Grafana.

## Architecture

```mermaid
flowchart LR
    PRIM["PRIM APIs<br/>(Île-de-France Mobilités)"]
    subgraph cluster["Kubernetes (k3s)"]
        beat["Scheduler<br/>Celery beat"]
        worker["Workers ×2<br/>Celery"]
        redis[("Redis<br/>queue, quota")]
        db[("PostgreSQL")]
        api["API<br/>FastAPI"]
        web["Web<br/>nginx + React"]
        prom["Prometheus"]
        graf["Grafana"]
    end
    user(["Browser"])
    hook(["Your webhook"])

    beat -- tasks --> redis --> worker
    worker -- "polls, within the quota" --> PRIM
    worker -- departures --> db
    worker -- "commute alerts" --> hook
    user -- HTTPS --> web -- "/api" --> api
    api --> db
    prom -- "/metrics" --> api
    graf --> prom
```

- **Only the web container is reachable from the internet.** It serves the frontend and
  forwards `/api` to the API. nginx blocks `/api/metrics`; Prometheus scrapes the API
  directly inside the cluster, and it and Grafana are not published. nginx passes the
  client's address to the API, which rate-limits on it.
- **One application image** (`deploy/docker/Dockerfile`) runs the API, the workers, the
  scheduler and the migrations; the command chooses the role. A **web image**
  (`deploy/docker/web.Dockerfile`) serves the built frontend with nginx. Both run as a
  regular user.
- **Two workers, one scheduler.** Polling goes on while a worker restarts. Each worker runs
  one task at a time: parsing the global feed takes about 450 MB.
- **Every application pod migrates the database before it starts**, under a PostgreSQL lock,
  so pods starting together take turns.
- **A nightly dump** of the database goes to its own volume, kept 14 days.
  `deploy/k8s/backup.sh` takes one on demand, lists them and restores one.

## How it works

A scheduler triggers three polling tasks against the Île-de-France Mobilités PRIM APIs:

| What | How often | Why |
|---|---|---|
| Next departures for the whole network | every 2 minutes | every RER B train at every station |
| Next departures at one station | every minute at commute hours | fresher data at one chosen station |
| Traffic info | every 5 minutes | disruptions |

Each train at each station becomes one row in PostgreSQL, updated at every poll until the
train has left, was cancelled, or disappeared. A quota guard in Redis keeps every API under
its limit of 1,000 requests a day.

### Data model

```mermaid
flowchart LR
    departures["<b>departures</b><br/>one row per train per station<br/>unique on (journey_ref, station_ref)<br/>times, outcome, delay"]
    stations["<b>stations</b><br/>ref: primary key<br/>name, section, position"]
    subscriptions["<b>subscriptions</b><br/>id: primary key<br/>station_ref → stations<br/>direction, days, time window, webhook"]
    alerts["<b>alerts</b><br/>id: primary key<br/>subscription_id → subscriptions<br/>kind, opened, resolved, notified"]
    disruptions["<b>disruptions</b><br/>id: primary key<br/>title, periods, stations named"]

    subscriptions -- "foreign key" --> stations
    alerts -- "foreign key,<br/>deleted with its subscription" --> subscriptions
    departures -. "same ids,<br/>no foreign key" .-> stations
```

An arrow goes from the table holding a reference to the table it points to. Each train
at each station is one row of `departures` (26 columns),
unique on `journey_ref` and `station_ref`, inserted the first time a feed lists it and
updated at every poll until it closes. The link from `departures` to `stations` is not a
foreign key, so that a station unknown to the reference list can never make a poll fail.

The `outcome` of a row follows this lifecycle. Only the global feed lists every departure,
so rows are closed after global polls only:

```mermaid
stateDiagram-v2
    [*] --> open : first listed by a feed
    open --> open : listed again, row updated
    open --> cancelled : over, last status CANCELLED
    open --> departed : over, not cancelled
    open --> unknown : left the feed more than 5 min before its time
    unknown --> open : listed again
    departed --> [*]
    cancelled --> [*]
```

A departure is over when the latest global feed no longer lists it, or still lists it
20 minutes after its expected time. One that leaves the feed well before its time is
neither counted as cancelled nor as on time: it stays `unknown`, and reopens if a feed lists
it again ([app/ingest/lifecycle.py](app/ingest/lifecycle.py)). Closing a row computes its
delay, its hour in Paris time and whether its last prediction was recent enough to be
reliable, so the analytics read indexed columns instead of recomputing them.

### One poll

A global poll, from the scheduler to the database:

```mermaid
sequenceDiagram
    participant beat as beat (scheduler)
    participant broker as Redis (broker)
    participant worker
    participant guard as Redis (quota, counters)
    participant PRIM
    participant db as PostgreSQL

    Note over beat: every even minute
    beat->>broker: poll_global (run in 20 s, expires in 110 s)
    broker->>worker: pop (atomic)
    worker->>guard: acquire(GLOBAL)
    Note over guard: under the daily cap and<br/>90 s since the last request:<br/>count it
    guard-->>worker: OK
    worker->>PRIM: GET estimated-timetable
    alt timeout, HTTP 429 or 5xx
        worker->>guard: acquire(GLOBAL, retry) from a reserve of 100
        worker->>PRIM: retry after 2 s, then 4 s (3 attempts at most)
    end
    PRIM-->>worker: feed, and the requests left today
    worker->>guard: align today's count with PRIM's
    Note over worker: parse: keep the RER B departures
    worker->>db: lock, load the rows this feed touches
    Note over worker: merge each observation into its row,<br/>close the departures gone from the feed
    worker->>db: commit
    worker->>guard: add to the counters Prometheus reads
```

PRIM rebuilds the global feed just after each even minute, so polling 20 seconds later gets
every version while it is fresh. A poll that has not started after 110 seconds is dropped:
the next one replaces it. A request PRIM refuses for good (a bad key, a malformed request)
is not retried, and a poll that fails is logged and counted, never raised, so the worker
carries on ([app/ingest/polling.py](app/ingest/polling.py)).

### Duplicate polls

Exactly-once delivery doesn't exist between processes: a lost acknowledgment, the broker
redelivering a task it believes lost, or a restarted scheduler replaying an overdue poll
can all run the same poll twice, and every duplicate spends the daily quota. Rather than
trusting the queue, Belate makes duplicates harmless where the side effects happen. Here, a
restarted scheduler replays an overdue poll just before the regular one:

```mermaid
sequenceDiagram
    participant beat as beat (scheduler)
    participant broker as Redis (broker)
    participant A as worker A
    participant B as worker B
    participant guard as Redis (quota guard)
    participant PRIM
    participant db as PostgreSQL

    Note over beat: restart: replays the overdue poll
    beat->>broker: poll_global
    broker->>A: pop (atomic)
    Note over beat: regular schedule
    beat->>broker: poll_global
    broker->>B: pop (atomic)
    A->>guard: acquire(GLOBAL)
    Note over guard: no request in the last 90 s:<br/>count it, last = now
    guard-->>A: OK
    A->>PRIM: GET estimated-timetable
    B->>guard: acquire(GLOBAL)
    Note over guard: less than 90 s since the last request
    guard-->>B: TooSoon: nothing sent, nothing counted
    PRIM-->>A: feed
    A->>db: merge by (train, station)
    Note over db: same observation twice<br/>leaves the same row
```

1. **One scheduler.** Its deployment uses the `Recreate` strategy, so an update stops the
   old scheduler before starting the new one, instead of running both for a moment.
2. **A check before every request to PRIM.** A Lua script in Redis enforces the daily cap
   and a minimum interval between requests in one atomic step, so two workers can never
   both pass it. A second global poll within 90 seconds is refused before anything is
   sent ([app/prim/quota.py](app/prim/quota.py)).
3. **Idempotent writes.** Each train at each station is one row, unique in the database,
   updated by every observation. Storing the same feed twice leaves the same state
   ([app/ingest/lifecycle.py](app/ingest/lifecycle.py)).

- [docs/data.md](docs/data.md): what the PRIM data contains, and the definitions used.
- [docs/runbook.md](docs/runbook.md): how to deploy and operate it.

## Running it

Two ways. Both read `.env` (copy `.env.example`; `PRIM_API_KEY` is the only value you must
add).

**Development**: the code runs on your machine, PostgreSQL and Redis in Docker. See
[Development](#development) below.

**Everything in Docker Compose**:

```sh
make stack-up     # builds the images, migrates, starts the 10 containers
```

The frontend is on http://localhost:8080 and the API behind it under `/api` (documentation
at `/api/docs`). Grafana is on http://localhost:3001 and Prometheus on http://localhost:9091.
`make stack-down` stops it and keeps the data.

To try the Kubernetes manifests locally on minikube, see
[Kubernetes](docs/runbook.md#kubernetes) in the runbook.

## API

`make api` serves it on http://localhost:8000, with interactive documentation at `/docs`.

| Endpoint | What it returns |
|---|---|
| `GET /stations` | The 47 stations, in line order |
| `GET /punctuality?window=7d&group_by=branch&group_by=hour` | Delay and cancellation figures, broken down by `branch`, `direction`, `station`, `day_type`, `hour` or `service_date`, and filtered by `direction`, `station` or `branch` |
| `GET /segments?direction=southbound` | Where trains lose or recover time between stops |
| `GET /cancellations` | Cancelled departures, in total and per day |
| `GET /waiting-time?station=...&direction=...` | Average wait by hour at a station |
| `GET /disruptions?active=true` | Disruptions PRIM publishes for the line |
| `GET /live?station=...` | Next trains at a station, with the time of the data |
| `POST`, `GET`, `DELETE /subscriptions` | Commute alerts, sent to a webhook |

`window` is a number of days or hours (`7d`, `24h`), up to 31 days.

Reading is open and rate limited per client address. Subscriptions require
`Authorization: Bearer <API_TOKEN>`; without an `API_TOKEN` in the configuration they are
closed. A subscription watches one station and direction on chosen weekdays, in a Paris-time
window, and notifies an `https` webhook once per incident:

- a disruption published by PRIM that applies now to the line or the station
- trains running well above the usual delay: the median of the last 30 minutes is over
  5 minutes and over the usual 90th percentile for that hour, with at least 3 trains
- 2 or more trains cancelled in the last 30 minutes

Webhook URLs must resolve to public addresses only. This is checked when the subscription is
created and before every notification, and redirects are not followed.

## Frontend

`make web` serves it on http://localhost:5173 and sends its `/api` requests to `make api`.

- **Overview**: the period's headline figures, delay by hour and by destination,
  cancellations per day, and the segments where trains lose the most time.
- **Line**: a diagram of the line with each station coloured by its average delay, by
  direction and hour.
- **Station**: the next trains, and the average wait and delay by hour.
- **My commute**: create and delete alerts (needs the API token).

Every chart has a table view, and every value shown on hover is also reachable with the
keyboard.

With no collected history the pages are empty. `make demo-data` fills a separate database
with 30 invented days; point the API at it to see the pages with data:

```sh
make demo-data
DATABASE_URL=postgresql+psycopg://belate:belate@localhost:5432/belate_bench make api
```

## Monitoring

The API exports Prometheus metrics at `/metrics`: requests to PRIM by outcome, quota used
per API, time of the last successful poll, departures stored and closed, parse errors, and
the API's own request count and response times. The workers run as several processes, so
their counters are kept in Redis and read back by the API at each scrape.

```sh
make api              # the API, which Prometheus scrapes
make monitoring-up    # Prometheus on localhost:9090, Grafana on localhost:3000 (admin / admin)
```

Grafana opens on a dashboard with the collector's health, quota use and API traffic.
Prometheus evaluates four alert rules (`deploy/monitoring/alerts.yml`), visible on
its Alerts page:

| Alert | Fires when |
|---|---|
| `IngestionStale` | no global poll stored data for more than 10 minutes |
| `CollectorSilent` | the collector reports nothing at all for 15 minutes |
| `QuotaNearlyUsed` | an API's daily quota is over 90% used |
| `PrimFailing` | more than half of the requests to PRIM fail for 10 minutes |

## Development

Requirements: `uv`, Node.js 22, Docker.

```sh
make setup   # install dependencies and git hooks
make up      # start PostgreSQL and Redis
make test    # backend and frontend tests (the integration tests start Docker containers)
make lint    # linters and type checks
make down    # stop PostgreSQL and Redis
```

The backend is type-checked with mypy in strict mode, and its integration tests run against
real PostgreSQL and Redis instances started in containers.

With a PRIM API key in `.env`, poll the real APIs:

```sh
make migrate   # create the tables
make worker    # in one terminal
make beat      # in another
make status    # data age and quota used today
```

Never commit `.env`.

## Deployment

Production is a single cloud VM running k3s. Traefik, the ingress controller that comes with
k3s, receives the traffic for belate.dev, and cert-manager obtains and renews its HTTPS
certificate from Let's Encrypt. The manifests are in `deploy/k8s/`: a Kustomize base, a
`dev` overlay for minikube and a `prod` overlay for the server. Secrets are created from an
env file by `deploy/k8s/create-secrets.sh` and never stored in the repository.

A version tag (`git tag v0.1.0 && git push origin v0.1.0`) runs the release workflow: the
tests, then both images built for x86 and ARM and pushed to GitHub's registry, then the
manifests applied on the server over SSH and a check of the live site. Rolling back is the
same workflow run with an earlier tag. Setting up the server, secrets and HTTPS is described
in [docs/runbook.md](docs/runbook.md).

## Data and licence

Real-time data from [Île-de-France Mobilités](https://www.iledefrance-mobilites.fr/) through
the [PRIM](https://prim.iledefrance-mobilites.fr/) portal, under the
[Licence Mobilités](https://prim.iledefrance-mobilites.fr/en/licences) (based on ODbL).
Station reference data from the IDFM open data portal. `tests/fixtures/prim/` holds a few
recorded PRIM responses, kept as they were received, so that the tests never call the API.
