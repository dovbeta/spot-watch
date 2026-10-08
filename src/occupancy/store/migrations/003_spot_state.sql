-- Фаза 3: стан паркомісць (пише воркер після злиття камер) і його історія.

CREATE TYPE spot_state AS ENUM ('free', 'occupied', 'unknown');

-- Поточний стан кожного місця. Оновлюється кожен цикл злиття (кілька секунд), тож тут і «чому так»:
-- evidence — спостереження зон з усіх камер, з яких склався стан.
CREATE TABLE spot_state_current (
  spot_id     int         PRIMARY KEY REFERENCES parking_spot(id) ON DELETE CASCADE,
  state       spot_state  NOT NULL DEFAULT 'unknown',
  since       timestamptz NOT NULL DEFAULT now(),   -- з якого моменту підтверджено цей стан
  p_occupied  real        NOT NULL DEFAULT 0.5,     -- злита ймовірність зайнятості
  confidence  real        NOT NULL DEFAULT 0,       -- 0..1, впевненість у поточному стані
  coverage    real        NOT NULL DEFAULT 0,       -- сумарна вага надійних спостережень (W)
  conflict    boolean     NOT NULL DEFAULT false,   -- камери тривало не згодні між собою
  evidence    jsonb       NOT NULL DEFAULT '[]',    -- [{zone_id, camera_id, p, quality, weight, omega, age_s}]
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Історія: один рядок — безперервний інтервал стану; відкритий інтервал має ended_at IS NULL.
CREATE TABLE spot_state_interval (
  id          bigserial   PRIMARY KEY,
  spot_id     int         NOT NULL REFERENCES parking_spot(id) ON DELETE CASCADE,
  state       spot_state  NOT NULL,
  started_at  timestamptz NOT NULL,
  ended_at    timestamptz,
  CHECK (ended_at IS NULL OR ended_at >= started_at)
);
CREATE INDEX spot_state_interval_spot_started ON spot_state_interval (spot_id, started_at DESC);
CREATE UNIQUE INDEX spot_state_interval_one_open ON spot_state_interval (spot_id) WHERE ended_at IS NULL;
