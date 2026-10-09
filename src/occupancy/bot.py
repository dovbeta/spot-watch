"""Telegram-бот: скільки й які місця вільні, і реальний кадр обраного місця з найкращої камери.

Бот читає ту саму БД і кеш кадрів (data_dir), що й портал, — нічого не пише. Кадр — останній знятий воркером
(раз на кілька секунд), обрізаний навколо місця, з контуром його зони.
  /free (або кнопка «Вільні місця») — підсумок і кнопки вільних місць;
  /plan (або кнопка «План двору») — план двору з поточним станом усіх місць (PNG зі схеми порталу);
  номер місця текстом («12», «К1-3», «місце 5») або кнопка — кадр місця і його стан.

Доступ — лише Telegram-користувачам і групам зі списку TELEGRAM_ALLOWED (id через кому): кадри двору в порталі
бачать лише оператори. Незнайомому бот відповідає його id — адміністратор додає його в .env.

Запуск:  python -m occupancy.bot   (TELEGRAM_BOT_TOKEN — від @BotFather; без нього бот просто чекає)
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from occupancy import live, scheme
from occupancy.camera.frames import FrameStore
from occupancy.config import load_config
from occupancy.store.repo import Repo

log = logging.getLogger("occupancy.bot")

FREE_BUTTON = "🅿️ Вільні місця"
PLAN_BUTTON = "🗺 План двору"
SCHEME_CLASS = {"free": "free", "occupied": "busy", "unknown": "unknown"}  # стан → клас місця на схемі
PLAN_SCALE = 2        # схема 520×850 → PNG 1040×1700: підписи місць читаються на телефоні
STATE_TEXT = {"free": "вільне ✅", "occupied": "зайняте 🚗", "unknown": "немає даних ❔",
              "disabled": "не відстежується"}
KIND_ICON = {"disabled": "♿", "ev": "⚡"}
KIND_TEXT = {"disabled": "для людей з інвалідністю", "ev": "зарядка електромобілів"}
COLOR = {"free": (80, 200, 60), "occupied": (40, 40, 220)}  # BGR; інше — сірий
FRAME_OLD_S = 60      # кадр старший — попереджаємо, що камера, можливо, недоступна
BUTTONS_PER_ROW = 5
MAX_PHOTO_W = 1280


class TelegramError(Exception):
    pass


class Telegram:
    """Мінімальний клієнт Bot API на stdlib (getUpdates, sendMessage, sendPhoto…)."""

    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, params: dict | None = None, files: dict[str, bytes] | None = None,
             timeout: float = 20) -> object:
        params = params or {}
        if files:
            body, ctype = _multipart(params, files)
        else:
            body, ctype = json.dumps(params).encode(), "application/json"
        req = urllib.request.Request(self.base + method, data=body, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:  # Telegram і на помилку відповідає JSON з description
            try:
                data = json.load(e)
            except ValueError:
                raise TelegramError(f"{method}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            # str(e) не містить адреси запиту, тож токен у лог не потрапляє
            raise TelegramError(f"{method}: {e}") from None
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('description')}")
        return data["result"]


def _multipart(fields: dict, files: dict[str, bytes]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, data in files.items():
        ext, ctype = ("png", "image/png") if data.startswith(b"\x89PNG") else ("jpg", "image/jpeg")
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{k}.{ext}"\r\n'
                   f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


# ---------- без мережі і БД (тестується окремо) ----------
def parse_allowed(raw: str) -> set[int]:
    """«123, -100456» → {123, -100456}; сміття ігнорується."""
    return {int(t) for t in re.split(r"[\s,;]+", raw or "") if re.fullmatch(r"-?\d+", t)}


def _norm(s: str) -> str:
    s = s.casefold().replace("k", "к")              # латинська K у «K1-3» → кирилична
    s = re.sub(r"місце|место|spot|№|#", " ", s)
    return re.sub(r"[\s_.–—]+", "-", s.strip()).strip("-")


def find_spot(text: str, spots: list[dict]) -> dict | None:
    """Місце за номером, як його пишуть люди: «12», «к1-3», «K1 3», «місце №5»."""
    key = _norm(text)
    return next((s for s in spots if _norm(s["number"]) == key), None) if key else None


def effective_state(spot: dict, alive: bool) -> str:
    """Стан для людини: застарілий (воркер не працює чи давно не оновлював) — «немає даних»."""
    if not spot["enabled"]:
        return "disabled"
    if not alive or spot["age_s"] is None or spot["age_s"] > live.STATE_STALE_S:
        return "unknown"
    return spot["state"]


def _label(spot: dict) -> str:
    icon = KIND_ICON.get(spot["kind"])
    return f"{icon} {spot['number']}" if icon else spot["number"]


def _summary(spots: list[dict], alive: bool) -> tuple[str, list[dict]]:
    """Підсумок двору одним реченням і вільні місця."""
    st = {s["id"]: effective_state(s, alive) for s in spots}
    free = [s for s in spots if st[s["id"]] == "free"]
    tracked = sum(1 for v in st.values() if v != "disabled")
    known = sum(1 for v in st.values() if v in ("free", "occupied"))
    if not alive:
        return "⚠️ Система розпізнавання зараз не працює — актуальних даних немає.", free
    if not free:
        return f"Вільних місць зараз немає (дані є для {known} з {tracked}).", free
    text = f"Вільно <b>{len(free)}</b> з {tracked}"
    return (text + f" (дані є для {known})." if known < tracked else text + "."), free


def free_message(spots: list[dict], alive: bool) -> tuple[str, dict]:
    """Підсумок двору і кнопки вільних місць."""
    text, free = _summary(spots, alive)
    if free:
        text += "\nОберіть місце, щоб побачити кадр з камери:"
    rows = [[{"text": _label(s), "callback_data": f"s:{s['id']}"} for s in free[i:i + BUTTONS_PER_ROW]]
            for i in range(0, len(free), BUTTONS_PER_ROW)]
    rows.append([{"text": "🔄 Оновити", "callback_data": "free"}, {"text": PLAN_BUTTON, "callback_data": "plan"}])
    return text, {"inline_keyboard": rows}


def plan_svg(spots: list[dict], alive: bool) -> str:
    """План двору (та сама схема, що в порталі) з поточним станом місць і легендою."""
    return scheme.Scheme(states={s["code"]: SCHEME_CLASS.get(effective_state(s, alive), "") for s in spots}).build()


def plan_png(spots: list[dict], alive: bool) -> bytes:
    import cairosvg  # потребує системної libcairo (є в образі), тому не на рівні модуля
    return cairosvg.svg2png(bytestring=plan_svg(spots, alive).encode(), scale=PLAN_SCALE)


def _ago(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return f"{s} с"
    if s < 3600:
        return f"{s // 60} хв"
    if s < 86400:
        return f"{s // 3600} год {s % 3600 // 60} хв"
    return f"{s // 86400} дн {s % 86400 // 3600} год"


def spot_caption(spot: dict, state: str, view: dict | None, tz: str, now: datetime | None = None) -> str:
    lines = [f"<b>Місце {spot['number']}</b> — {STATE_TEXT.get(state, state)}"]
    if spot["kind"] in KIND_TEXT:
        lines[0] += f"\n{KIND_ICON[spot['kind']]} {KIND_TEXT[spot['kind']]}"
    if state in ("free", "occupied") and spot.get("since"):
        since = datetime.fromisoformat(spot["since"])
        now = now or datetime.now(since.tzinfo)
        lines.append(f"з {since.astimezone(ZoneInfo(tz)):%H:%M} ({_ago((now - since).total_seconds())})")
    if spot.get("conflict") and state != "disabled":
        lines.append("⚠️ камери не згодні між собою")
    if view:
        age = view["frame_age_s"]
        line = f"📷 {view['camera_name']} · кадр {_ago(age)} тому"
        if age > FRAME_OLD_S:
            line += " — камера, можливо, недоступна"
        lines.append(line)
    else:
        lines.append("Кадру немає: місце не розмічене на жодній камері або камери ще не дали кадрів.")
    return "\n".join(lines)


def render_spot(jpeg: bytes, polygon: list[list[float]], state: str) -> bytes:
    """Кадр, обрізаний навколо зони місця (з контекстом), з контуром зони; поза зоною трохи темніше."""
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("кадр не декодується")
    h, w = img.shape[:2]
    pts = np.array([[x * w, y * h] for x, y in polygon], np.int32)
    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [pts], 255)
    dim = (img * 0.6).astype(np.uint8)
    img = np.where(mask[..., None] > 0, img, dim)
    cv2.polylines(img, [pts], True, COLOR.get(state, (170, 170, 170)), max(2, w // 300), cv2.LINE_AA)
    # кроп з пропорціями кадру: утричі більший за зону, але не менше половини кадру
    x0, y0 = pts.min(0)
    x1, y1 = pts.max(0)
    cw = min(w, max(w * 0.5, (x1 - x0) * 3, (y1 - y0) * 3 * w / h))
    ch = cw * h / w
    cx = min(max((x0 + x1) / 2, cw / 2), w - cw / 2)
    cy = min(max((y0 + y1) / 2, ch / 2), h - ch / 2)
    img = img[int(cy - ch / 2):int(cy + ch / 2), int(cx - cw / 2):int(cx + cw / 2)]
    if img.shape[1] > MAX_PHOTO_W:
        img = cv2.resize(img, (MAX_PHOTO_W, round(img.shape[0] * MAX_PHOTO_W / img.shape[1])),
                         interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ValueError("не вдалося закодувати кадр")
    return buf.tobytes()


# ---------- бот ----------
class Bot:
    def __init__(self, repo, frames: FrameStore, tg: Telegram, allowed: set[int], tz: str):
        self.repo, self.frames, self.tg, self.allowed, self.tz = repo, frames, tg, allowed, tz
        self.stop_event = threading.Event()

    def stop(self, *_):
        self.stop_event.set()

    # --- відповіді ---
    def _menu(self) -> dict:
        return {"keyboard": [[{"text": FREE_BUTTON}, {"text": PLAN_BUTTON}]], "resize_keyboard": True,
                "is_persistent": True}

    def send_text(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if markup:
            params["reply_markup"] = markup
        self.tg.call("sendMessage", params)

    def send_help(self, chat_id: int) -> None:
        self.send_text(chat_id, "Я показую вільні паркомісця двору і кадр з камери обраного місця.\n\n"
                                f"• «{FREE_BUTTON}» або /free — вільні місця;\n"
                                f"• «{PLAN_BUTTON}» або /plan — план двору зі станом усіх місць;\n"
                                "• номер місця (напр. <code>12</code> або <code>К1-3</code>) — кадр і стан місця.",
                       self._menu())

    def send_free(self, chat_id: int) -> None:
        alive, _ = live.worker_alive(self.repo)
        text, markup = free_message(self.repo.occupancy_current(), alive)
        self.send_text(chat_id, text, markup)

    def send_plan(self, chat_id: int) -> None:
        alive, _ = live.worker_alive(self.repo)
        spots = self.repo.occupancy_current()
        text, _free = _summary(spots, alive)
        caption = f"{text}\nСтаном на {datetime.now(ZoneInfo(self.tz)):%H:%M}. Напишіть номер місця — надішлю кадр."
        markup = {"inline_keyboard": [[{"text": "🔄 Оновити", "callback_data": "plan"},
                                       {"text": FREE_BUTTON, "callback_data": "free"}]]}
        self.tg.call("sendPhoto", {"chat_id": chat_id, "parse_mode": "HTML", "caption": caption,
                                   "reply_markup": markup}, files={"photo": plan_png(spots, alive)}, timeout=60)

    def send_spot(self, chat_id: int, spot_id: int) -> None:
        v = live.spot_views(self.repo, self.frames, spot_id)
        if v is None:
            self.send_text(chat_id, "Такого місця немає.")
            return
        spot = v["spot"]
        alive, _ = live.worker_alive(self.repo)
        state = effective_state(spot, alive)
        markup = {"inline_keyboard": [[{"text": "🔄 Оновити", "callback_data": f"s:{spot_id}"},
                                       {"text": FREE_BUTTON, "callback_data": "free"}]]}
        for view in v["views"]:
            if view["frame_age_s"] is None:
                continue
            try:
                photo = render_spot(self.frames.latest_path(view["camera_id"]).read_bytes(), view["polygon"], state)
            except (OSError, ValueError) as e:  # файл саме замінюють чи битий — пробуємо наступну камеру
                log.warning("camera %s frame: %s", view["camera_id"], e)
                continue
            self.tg.call("sendPhoto", {"chat_id": chat_id, "parse_mode": "HTML", "reply_markup": markup,
                                       "caption": spot_caption(spot, state, view, self.tz)},
                         files={"photo": photo}, timeout=60)
            return
        self.send_text(chat_id, spot_caption(spot, state, None, self.tz), markup)

    # --- вхідні ---
    def _allowed(self, user: dict | None, chat: dict | None) -> bool:
        return bool((user and user.get("id") in self.allowed) or (chat and chat.get("id") in self.allowed))

    def handle(self, upd: dict) -> None:
        if "callback_query" in upd:
            q = upd["callback_query"]
            chat = (q.get("message") or {}).get("chat")
            if not self._allowed(q.get("from"), chat):
                self.tg.call("answerCallbackQuery", {"callback_query_id": q["id"], "text": "Доступ закрито"})
                return
            self.tg.call("answerCallbackQuery", {"callback_query_id": q["id"]})
            if not chat:
                return
            data = q.get("data") or ""
            if data == "free":
                self.send_free(chat["id"])
            elif data == "plan":
                self.send_plan(chat["id"])
            elif data.startswith("s:") and data[2:].isdigit():
                self.send_spot(chat["id"], int(data[2:]))
            return
        msg = upd.get("message")
        if not msg or "text" not in msg:
            return
        chat, user, text = msg["chat"], msg.get("from"), msg["text"].strip()
        if not self._allowed(user, chat):
            log.warning("denied: user %s (@%s), chat %s", user and user.get("id"), user and user.get("username"),
                        chat["id"])
            self.send_text(chat["id"], "Доступ закрито. Передайте адміністратору ваш Telegram ID: "
                                       f"<code>{(user or chat)['id']}</code>")
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@", 1)[0].lower() if cmd.startswith("/") else ""
        if cmd in ("/start", "/help"):
            self.send_help(chat["id"])
        elif cmd == "/free" or text == FREE_BUTTON or _norm(text) in ("вільні", "вільно", "free"):
            self.send_free(chat["id"])
        elif cmd == "/plan" or text == PLAN_BUTTON or _norm(text) in ("план", "plan", "схема"):
            self.send_plan(chat["id"])
        else:
            query = arg if cmd == "/spot" else text
            spot = find_spot(query, self.repo.list_spots())
            if spot:
                self.send_spot(chat["id"], spot["id"])
            else:
                self.send_text(chat["id"], "Не знайшов такого місця. Напишіть номер, напр. <code>12</code> "
                                           "або <code>К1-3</code>, чи натисніть «Вільні місця».", self._menu())

    def run(self) -> None:
        try:
            me = self.tg.call("getMe")
            log.info("bot @%s started, allowed ids: %s", me.get("username"), sorted(self.allowed) or "НІХТО")
            self.tg.call("setMyCommands", {"commands": [{"command": "free", "description": "Вільні місця"},
                                                        {"command": "plan", "description": "План двору"},
                                                        {"command": "help", "description": "Як користуватися"}]})
        except TelegramError as e:
            log.error("Telegram: %s", e)
        offset = 0
        while not self.stop_event.is_set():
            try:
                updates = self.tg.call("getUpdates", {"offset": offset, "timeout": 50,
                                                      "allowed_updates": ["message", "callback_query"]}, timeout=65)
            except TelegramError as e:
                log.warning("%s", e)
                self.stop_event.wait(5)
                continue
            for u in updates:
                offset = max(offset, u["update_id"] + 1)
                try:
                    self.handle(u)
                except Exception:  # одна невдала відповідь не має зупинити бота
                    log.exception("update %s", u.get("update_id"))


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if not token:  # сервіс є в compose завжди; без токена — не падаємо в циклі перезапусків, а чекаємо
        log.info("TELEGRAM_BOT_TOKEN не задано — бот вимкнений")
        stop.wait()
        return
    cfg = load_config()
    bot = Bot(Repo(cfg["database_url"], max_size=2), FrameStore(cfg["data_dir"]), Telegram(token),
              parse_allowed(os.environ.get("TELEGRAM_ALLOWED", "")), cfg.get("timezone", "Europe/Kyiv"))
    signal.signal(signal.SIGTERM, bot.stop)
    signal.signal(signal.SIGINT, bot.stop)
    bot.run()


if __name__ == "__main__":
    main()
