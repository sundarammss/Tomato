# Tomato architecture

[Live API](https://tomato.indiasouthcentral.cloudapp.azure.com/docs) · [Run locally](README.md#first-run) · [Deploy on Azure](AZURE.md)

PostgreSQL decides who owns an order and which rider slots are occupied. Redis answers where a rider was last seen. The HTTP request that marks an order ready commits a dispatch job alongside the order change. A separate worker chooses the rider.

## System diagram

```mermaid
flowchart LR
    subgraph VM["Azure VM"]
        Edge["Caddy"] <--> API["FastAPI and SSE gateway"]
        API <-->|Orders, events and jobs| DB[("PostgreSQL + Procrastinate")]
        Worker["Dispatch worker"] <-->|Jobs, offers and locks| DB
        API <-->|Pings, notifications and limits| Cache[("Redis GEO and Pub/Sub")]
        Worker -->|Nearby online riders| Cache
    end
    Client["Customer, restaurant, rider, admin"] <-->|HTTPS and SSE| Edge
    Pay["Mock payment provider"] -->|Signed webhook| Edge
    API <-->|Filtered terms and tool selection| AI["OpenRouter"]
```

Only Caddy publishes application ports. The API and worker run from the same image with separate commands and connection pools. The local development stack connects directly to FastAPI. [Readiness](src/app/modules/health.py) checks PostgreSQL, the queue schema and Redis. The Azure Compose file separately checks for a recent worker heartbeat.

## Data model

| PostgreSQL tables | Relationships and guarantees |
|---|---|
| [actors, restaurants, riders, rider_slots](src/app/modules/actors/models.py) | A JWT subject identifies an actor. The stored role must match the claim. A restaurant has pickup coordinates. Each rider has one numbered slot per capacity unit, keyed by rider ID and slot number. |
| [orders, order_events, order_idempotency](src/app/modules/orders/models.py) | Each order references a customer, restaurant and optional assigned rider. Amounts are integer paise. Each committed change appends an event. The customer ID and idempotency key identify a request fingerprint and its order. Reusing a key with different input returns 409. |
| [payment_events, payment_deliveries](src/app/modules/payments/models.py) | The provider event ID is unique. A partial unique index permits one applied payment per order. Strict mode also records a unique digest of the authenticated signature for replay rejection. |
| [offers, route_stops](src/app/modules/dispatch/models.py) | Each attempt references an order and a rider slot. Pending and accepted offers hold slots. Unique indexes limit each order and slot to one hold and each order to one accepted attempt across its history. A paired route links four ordered stops to two offers. |
| Procrastinate tables | PostgreSQL stores scheduled jobs, queueing locks and worker heartbeats. Install the queue schema once on an empty database alongside the [application migrations](migrations/versions). |

Redis holds the latest GEO point per rider, a per-rider location hash with a 60-second expiry, notification channels and short-lived rate counters. An expired hash makes the rider ineligible even if the GEO entry remains. Searches prune stale entries after rechecking presence.

## From payment to delivery

1. A customer creates a **PLACED** order. The webhook verifies the timestamp and HMAC over the original bytes. A matching amount marks the order paid. The owning restaurant can then set **ACCEPTED**, followed by **READY**.
2. The [status transaction](src/app/modules/orders/service.py) records READY and [enqueues dispatch](src/app/infrastructure/enqueue.py) using the same database connection. A failed enqueue rolls back the status change. The worker only sees committed work.
3. [Candidate search](src/app/modules/riders/service.py) ranks riders within 5 km by distance, breaking ties by rider ID. It filters stale locations, full riders and riders already tried in this round. When all available candidates have been tried, a later retry can begin another round.
4. The worker locks orders, riders and numbered slots in stable order. It [rechecks ranking and capacity](src/app/modules/dispatch/reservations.py) before committing a pending offer and its expiry job together. If two workers compete, the database constraints prevent duplicate reservations. Pending offers count against capacity immediately.
5. [Acceptance](src/app/modules/dispatch/acceptance.py) verifies ownership and presence, then reads the PostgreSQL clock after locking. At or beyond the 30-second deadline it rejects a first acceptance with 409, even if expiry processing is behind. The expiry job releases the hold and queues another search. Repeating a winning acceptance returns the same assignment.
6. An accepted rider keeps the existing slot. The order stays **READY** until the assigned rider sets **PICKED_UP**, then **DELIVERED**. Delivery releases the slot. The customer may cancel while PLACED. The restaurant or admin may cancel through READY. Cancellation releases any hold and revokes rider access.

Every five seconds the [recovery task](src/app/modules/dispatch/recovery.py) checks for stalled workers, overdue offers and waiting orders missing a job. Duplicate jobs recheck current state. See [race tests](tests/test_dispatch_integration.py) and [delivery tests](tests/test_delivery_integration.py).

## Tracking and support

[Rider pings](src/app/modules/riders/presence.py) arrive every five seconds. A Redis script rejects older receipt times, updates the point and expiry, and signals subscribers. PostgreSQL still checks actor identity on each request. The [SSE gateway](src/app/modules/tracking/service.py) authorizes the customer and subscribes before reading a snapshot. It listens for rider changes only after assignment and rechecks ownership and terminal status before returning coordinates.

The [ETA calculation](src/app/modules/tracking/domain.py) follows the pickup and delivery legs or the remaining accepted route through this customer's stop. It uses Haversine distance, a 1.3 road factor and 25 km/h by default. The active ETA becomes unknown on loss of fresh location. Delivery ends the stream with zero ETA and no location.

The [support provider](src/app/modules/support/provider.py) can select three read-only tools. All accept an empty JSON object. The server binds the authenticated customer and order, then [reads the facts](src/app/modules/support/tools.py) again after model selection.

| Tool name | Result |
|---|---|
| `order_snapshot` | Current order stage, payment state and assignment |
| `tracking_eta` | Order facts, rider freshness and travel estimate |
| `delay_evidence` | Tracking facts plus the [delay classification](src/app/modules/support/delay.py) based on timestamps, offers, presence and available supply |

The server renders answers from these facts and ignores model prose. When a free backup is configured, the API can retry an invalid call or transient failure once within the original deadline. It executes only validated calls. If credentials are missing or selection fails, the server selects the tools locally and returns `mode=fallback`. The admin report reads delay evidence directly. Insufficient evidence yields `UNKNOWN`.

## Trade-offs

| Decision | Benefit | Cost or limit |
|---|---|---|
| One VM, separate API and worker | Simple deployment and one transactional queue | One host failure affects all services. Named volumes need off-host backups. |
| PostgreSQL row locks and numbered slots | Capacity remains enforceable across workers and retries | A busy pickup creates lock contention. Grouped first offers can reuse a ranking at identical coordinates. Dispersed pickups require more searches. |
| Redis for live state | Frequent pings avoid writing location history to PostgreSQL | GEO reads and SQL locks have separate clocks and transactions. A rider can move after the last check. Redis loss requires fresh pings. |
| SSE snapshots with Pub/Sub signals | Customers can reconnect to current state. A five-second idle refresh catches missed signals. | Rapid updates can coalesce. There is no historical event replay. |
| Distance-based travel time | ETA updates on movement without an external routing service | It omits traffic, preparation and stop dwell time. A paired itinerary guides the rider. Status transitions remain independent for each order. |
| Surge-aware retries | Nearby demand, supply and waiting time affect the next search | The policy preserves the 5 km radius and nearest-first ranking. Rider polling and acceptance add latency after the offer is created. |
