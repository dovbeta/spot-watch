-- Фаза 1: користувачі порталу, камери, журнал їхніх статусів, пульс воркера.

-- Користувачі та сесії — як у parking_camera (вхід за логіном/паролем, cookie з випадковим токеном).
-- role: admin — усе, включно з камерами й розміткою; operator — + кадри і перевірка точності; viewer — схема і статистика.
CREATE TABLE users (
  id                  serial PRIMARY KEY,
  username            text        NOT NULL UNIQUE,   -- завжди в нижньому регістрі
  display_name        text,
  password_hash       text        NOT NULL,          -- scrypt$N$r$p$salt$hash
  role                text        NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
  disabled            boolean     NOT NULL DEFAULT false,
  created_at          timestamptz NOT NULL DEFAULT now(),
  password_changed_at timestamptz NOT NULL DEFAULT now(),
  last_login_at       timestamptz
);

-- У БД лежить лише SHA-256 токена: витік таблиці не дає змоги увійти чужою сесією.
CREATE TABLE user_sessions (
  token_hash   text        PRIMARY KEY,
  user_id      int         NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  ip           text,
  user_agent   text
);
CREATE INDEX user_sessions_user_id ON user_sessions (user_id);

CREATE TYPE cam_status AS ENUM ('online', 'degraded', 'offline', 'displaced', 'disabled');

CREATE TABLE camera (
  id               serial      PRIMARY KEY,
  name             text        NOT NULL UNIQUE,
  rtsp_url_secret  text        NOT NULL,             -- Fernet(SECRET_KEY); в API не віддається, лише маска
  enabled          boolean     NOT NULL DEFAULT true,
  poll_interval_s  real        NOT NULL DEFAULT 3 CHECK (poll_interval_s BETWEEN 1 AND 60),
  note             text,
  -- нижче пише воркер
  status           cam_status  NOT NULL DEFAULT 'offline',
  status_reason    text,                             -- frozen / dark / overexposed / … — для UI
  status_since     timestamptz NOT NULL DEFAULT now(),
  last_frame_at    timestamptz,
  last_error       text,
  frame_w          int,
  frame_h          int,
  reference_at     timestamptz,                      -- коли зафіксовано референсний кадр (файл — data_dir/reference)
  reference_reset  boolean     NOT NULL DEFAULT false, -- адмін попросив взяти новий референсний кадр
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

-- Журнал зміни статусів (смуга доступності за добу, «коли камера впала»).
CREATE TABLE camera_status_event (
  id         bigserial   PRIMARY KEY,
  camera_id  int         NOT NULL REFERENCES camera(id) ON DELETE CASCADE,
  status     cam_status  NOT NULL,
  reason     text,
  at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX camera_status_event_cam_at ON camera_status_event (camera_id, at DESC);

-- Пульс процесів воркера: якщо воркер не живий, статуси камер у БД застарілі — UI це показує.
CREATE TABLE worker_status (
  name         text        PRIMARY KEY,
  pid          int,
  version      text,
  started_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  info         jsonb
);
