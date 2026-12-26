-- Read-only audit on the disposable evaluation DB. Use a different pickup
-- latitude per run. Count a pending reservation from offer creation and
-- an accepted one until delivery. Expired offers end at the deadline.
WITH attempts AS (
  SELECT r.pickup_lat, o.id, o.status, o.rider_id AS winner, f.rider_id,
         f.state, f.created_at, f.accepted_at,
         CASE WHEN f.state = 'EXPIRED' THEN f.expires_at
              WHEN f.state IN ('CANCELLED', 'COMPLETED') THEN o.updated_at
              ELSE 'infinity'::timestamptz END AS released
  FROM orders o JOIN restaurants r ON r.actor_id = o.restaurant_id
  LEFT JOIN offers f ON f.order_id = o.id
), per_order AS (
  SELECT pickup_lat, id, status, count(accepted_at) AS winners,
         count(*) FILTER (WHERE state IN ('PENDING', 'ACCEPTED')) AS held,
         count(*) FILTER (WHERE state = 'EXPIRED') AS expired,
         bool_or(winner IS DISTINCT FROM rider_id) FILTER (WHERE accepted_at IS NOT NULL) AS mismatch
  FROM attempts GROUP BY pickup_lat, id, status
), changes AS (
  SELECT pickup_lat, rider_id, created_at AS at_time, 1 AS delta FROM attempts
  UNION ALL
  SELECT pickup_lat, rider_id, released, -1 FROM attempts
), occupancy AS (
  SELECT pickup_lat, capacity,
         sum(delta) OVER (PARTITION BY rider_id ORDER BY at_time, delta) AS used
  FROM changes JOIN riders ON actor_id = rider_id
), peaks AS (
  SELECT pickup_lat, max(used) AS peak, count(*) FILTER (WHERE used > capacity) AS over_capacity
  FROM occupancy GROUP BY pickup_lat
)
SELECT pickup_lat, count(*) AS orders, count(*) FILTER (WHERE status='DELIVERED') AS delivered,
       count(*) FILTER (WHERE winners <> 1 OR mismatch) AS incorrect_winners,
       sum(held) AS held, sum(expired) AS expired, peak, over_capacity
FROM per_order LEFT JOIN peaks USING (pickup_lat)
GROUP BY pickup_lat, peak, over_capacity ORDER BY pickup_lat;

-- Separate durable worker times from HTTP delays and the rider's polling cadence.
WITH delays AS (
  SELECT r.pickup_lat,
         extract(epoch FROM f.created_at - e.occurred_at) * 1000 AS offer_ms,
         extract(epoch FROM f.accepted_at - e.occurred_at) * 1000 AS assignment_ms
  FROM order_events e
  JOIN orders o ON o.id = e.order_id
  JOIN restaurants r ON r.actor_id = o.restaurant_id
  JOIN offers f ON f.order_id = o.id AND f.attempt = 1
  WHERE e.new_status = 'READY' AND e.assignment_offer_id IS NULL
)
SELECT pickup_lat, count(*) AS first_offers,
       round(percentile_cont(0.50) WITHIN GROUP (ORDER BY offer_ms)) AS offer_p50_ms,
       round(percentile_cont(0.95) WITHIN GROUP (ORDER BY offer_ms)) AS offer_p95_ms,
       round(percentile_cont(0.95) WITHIN GROUP (ORDER BY assignment_ms)) AS first_accept_p95_ms
FROM delays GROUP BY pickup_lat ORDER BY pickup_lat;

-- Four stops and two distinct orders with one rider per persisted pair.
WITH routes AS (
  SELECT s.route_id, min(r.pickup_lat) AS pickup_lat, count(*) AS stops,
         count(DISTINCT f.order_id) AS orders, count(DISTINCT f.rider_id) AS riders,
         count(DISTINCT f.order_id) FILTER (WHERE f.accepted_at IS NOT NULL) AS accepted
  FROM route_stops s
  JOIN offers f ON f.id = s.offer_id
  JOIN orders o ON o.id = f.order_id
  JOIN restaurants r ON r.actor_id = o.restaurant_id
  GROUP BY s.route_id
)
SELECT pickup_lat, count(*) AS planned_pairs,
       count(*) FILTER (WHERE accepted = 2) AS accepted_pairs,
       count(*) FILTER (WHERE stops <> 4 OR orders <> 2 OR riders <> 1) AS invalid_pairs
FROM routes GROUP BY pickup_lat ORDER BY pickup_lat;
