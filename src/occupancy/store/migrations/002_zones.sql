-- Фаза 2: паркомісця і зони спостереження (розмітка на кадрах камер).

-- Логічне місце двору. Перелік і положення на схемі — у occupancy/scheme.py; API при старті
-- синхронізує таблицю з ним (Repo.sync_spots), тож місця тут не створюються руками.
CREATE TABLE parking_spot (
  id          serial      PRIMARY KEY,
  code        text        NOT NULL UNIQUE,          -- id місця на схемі двору: S12, K1-3
  number      text        NOT NULL UNIQUE,          -- номер, як підписано на схемі: 12, К1-3
  kind        text        NOT NULL DEFAULT 'regular' CHECK (kind IN ('regular', 'disabled', 'ev')),
  sort_order  int         NOT NULL,                 -- порядок нумерації (для «ряду» в редакторі)
  enabled     boolean     NOT NULL DEFAULT true,    -- false — місце недоступне (ремонт, заблоковано)
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Полігон місця на кадрі конкретної камери. Одне місце може бути видно з кількох камер (кілька зон),
-- але на одній камері в місця — максимум одна зона. Координати нормалізовані 0..1 відносно кадру.
CREATE TABLE observation_zone (
  id          serial      PRIMARY KEY,
  camera_id   int         NOT NULL REFERENCES camera(id) ON DELETE CASCADE,
  spot_id     int         NOT NULL REFERENCES parking_spot(id) ON DELETE CASCADE,
  polygon     jsonb       NOT NULL,                 -- [[x,y],...], 4–12 вершин
  weight      real        NOT NULL DEFAULT 1.0 CHECK (weight BETWEEN 0 AND 2),  -- якість ракурсу, задає адмін
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (camera_id, spot_id)
);
CREATE INDEX observation_zone_spot ON observation_zone (spot_id);

-- Версія розмітки камери: збереження з неактуальною версією відхиляється (два адміни не перетруть одне одного).
ALTER TABLE camera ADD COLUMN zones_version int NOT NULL DEFAULT 0;
