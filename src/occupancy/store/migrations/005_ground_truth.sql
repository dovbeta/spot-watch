-- Фаза 6: еталонні мітки для вимірювання точності (оператор дивиться кадри і каже, що насправді).

CREATE TABLE ground_truth_label (
  id          bigserial   PRIMARY KEY,
  spot_id     int         NOT NULL REFERENCES parking_spot(id) ON DELETE CASCADE,
  ts          timestamptz NOT NULL,                  -- момент кадрів, які бачив оператор
  state       text        NOT NULL CHECK (state IN ('free', 'occupied', 'unseen')),  -- що насправді
  predicted   spot_state  NOT NULL,                  -- що в той момент показувала система
  p_occupied  real,                                  -- злита ймовірність системи
  evidence    jsonb       NOT NULL DEFAULT '[]',     -- спостереження камер на той момент
  frames      jsonb       NOT NULL DEFAULT '[]',     -- [{camera_id, file}] — копії кадрів (data/ground_truth)
  labeled_by  text        NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ground_truth_label_ts ON ground_truth_label (ts DESC);
CREATE INDEX ground_truth_label_spot ON ground_truth_label (spot_id, ts DESC);
