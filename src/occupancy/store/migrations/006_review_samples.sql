-- «Перевірка розмітки»: вибірка того, що детектор бачить у зонах (раз на review.sample_s, типово 2 хв на камеру).
-- З неї видно зміщені зони, авто на межі двох місць, закриті й невпевнені зони. Ретенція — review.keep_days.

-- Нерухоме авто на кадрі: нижня частина рамки (footprint, де колеса), нормалізована 0..1, і зони, до яких
-- його віднесено (порожньо — авто стоїть поза розміткою).
CREATE TABLE footprint_sample (
  ts         timestamptz NOT NULL,
  camera_id  int         NOT NULL REFERENCES camera(id) ON DELETE CASCADE,
  zone_ids   int[]       NOT NULL DEFAULT '{}',
  x0 real NOT NULL, y0 real NOT NULL, x1 real NOT NULL, y1 real NOT NULL,
  score      real        NOT NULL
);
CREATE INDEX footprint_sample_cam_ts ON footprint_sample (camera_id, ts);

-- Стан зони в той самий момент.
CREATE TABLE zone_sample (
  ts        timestamptz NOT NULL,
  zone_id   int         NOT NULL REFERENCES observation_zone(id) ON DELETE CASCADE,
  p_hat     real        NOT NULL,
  quality   real        NOT NULL,
  occluded  real        NOT NULL
);
CREATE INDEX zone_sample_zone_ts ON zone_sample (zone_id, ts);
