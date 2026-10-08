-- Фаза 5: поміхвилинний знімок двору — основа статистики (заповненість по годинах, днях, теплокарта).
-- Пише воркер раз на хвилину; хвилин, коли воркер не працював, немає (а не «невідомо» — їх просто не рахуємо).

CREATE TABLE occupancy_sample (
  ts        timestamptz PRIMARY KEY,   -- початок хвилини
  total     int NOT NULL,              -- увімкнені місця
  free      int NOT NULL,
  occupied  int NOT NULL,
  unknown   int NOT NULL               -- без надійних даних (зокрема нерозмічені місця)
);

-- Заповнення з уже накопиченої історії інтервалів (з першої хвилини після старту детекції до зараз).
INSERT INTO occupancy_sample(ts, total, free, occupied, unknown)
SELECT m.ts,
       count(*),
       count(*) FILTER (WHERE i.state = 'free'),
       count(*) FILTER (WHERE i.state = 'occupied'),
       count(*) FILTER (WHERE i.state IS NULL OR i.state = 'unknown')
FROM generate_series(
       (SELECT date_trunc('minute', min(started_at)) + interval '1 minute' FROM spot_state_interval),
       date_trunc('minute', now()) - interval '1 minute',
       interval '1 minute') AS m(ts)
CROSS JOIN parking_spot s
LEFT JOIN spot_state_interval i
       ON i.spot_id = s.id AND i.started_at <= m.ts AND (i.ended_at IS NULL OR i.ended_at > m.ts)
WHERE s.enabled
GROUP BY m.ts;
