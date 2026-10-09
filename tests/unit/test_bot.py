"""Telegram-бот без мережі і БД: Telegram і репозиторій підмінені."""
from datetime import datetime, timezone

import cv2
import numpy as np
import pytest

from occupancy import bot
from occupancy.camera.frames import FrameStore

SQ = [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]]


def spot(id, number, state="free", kind="regular", enabled=True, age_s=1.0, since="2026-10-09T10:00:00.000+00:00"):
    return {"id": id, "code": f"S{number}", "number": number, "kind": kind, "enabled": enabled, "state": state,
            "since": since, "p_occupied": 0.1, "confidence": 0.9, "coverage": 1, "conflict": False,
            "updated_at": since, "age_s": age_s, "evidence": []}


class FakeRepo:
    def __init__(self):
        self.spots = [spot(1, "1"), spot(2, "2", "occupied"), spot(3, "К1-3", kind="ev"), spot(4, "4", "unknown")]
        self.zones = {1: [{"zone_id": 1, "camera_id": 7, "camera_name": "Двір", "polygon": SQ, "weight": 1.0}]}
        self.worker_age = 1.0

    def workers(self):
        return [{"name": "worker", "age_s": self.worker_age}]

    def occupancy_current(self):
        return self.spots

    def list_spots(self):
        return self.spots

    def spot_zones(self, spot_id):
        return self.zones.get(spot_id, [])


class FakeTelegram:
    def __init__(self):
        self.calls = []

    def call(self, method, params=None, files=None, timeout=20):
        self.calls.append((method, params, files))
        return True


def jpeg(w=640, h=360):
    ok, buf = cv2.imencode(".jpg", np.full((h, w, 3), 128, np.uint8))
    return buf.tobytes()


@pytest.fixture
def b(tmp_path):
    frames = FrameStore(tmp_path)
    return bot.Bot(FakeRepo(), frames, FakeTelegram(), {100}, "Europe/Kyiv")


def msg(text, user=100, chat=None):
    return {"update_id": 1, "message": {"text": text, "from": {"id": user}, "chat": {"id": chat or user}}}


def test_parse_allowed():
    assert bot.parse_allowed(" 123, -100456;x 7 ") == {123, -100456, 7}
    assert bot.parse_allowed("") == set()


@pytest.mark.parametrize("text,number", [("1", "1"), ("місце 2", "2"), ("№2", "2"), ("к1-3", "К1-3"),
                                         ("K1 3", "К1-3"), ("К1-3", "К1-3")])
def test_find_spot(text, number):
    assert bot.find_spot(text, FakeRepo().spots)["number"] == number


def test_find_spot_unknown():
    assert bot.find_spot("13", FakeRepo().spots) is None and bot.find_spot("місце", FakeRepo().spots) is None


def test_stale_state_is_unknown():
    s = spot(1, "1")
    assert bot.effective_state(s, True) == "free"
    assert bot.effective_state(s, False) == "unknown"
    assert bot.effective_state({**s, "age_s": 300}, True) == "unknown"
    assert bot.effective_state({**s, "enabled": False}, True) == "disabled"


def test_free_message_buttons_only_free():
    text, kb = bot.free_message(FakeRepo().spots, True)
    assert "<b>2</b> з 4" in text and "дані є для 3" in text
    buttons = [x["callback_data"] for row in kb["inline_keyboard"] for x in row]
    assert buttons == ["s:1", "s:3", "free", "plan"]
    assert kb["inline_keyboard"][0][1]["text"] == "⚡ К1-3"
    text, _ = bot.free_message(FakeRepo().spots, False)
    assert "не працює" in text


def test_caption():
    now = datetime(2026, 10, 9, 10, 25, tzinfo=timezone.utc)
    c = bot.spot_caption(spot(1, "1"), "free", {"camera_name": "Двір", "frame_age_s": 3}, "Europe/Kyiv", now)
    assert "Місце 1</b> — вільне" in c and "з 13:00 (25 хв)" in c and "Двір · кадр 3 с тому" in c
    c = bot.spot_caption(spot(1, "1"), "unknown", {"camera_name": "Двір", "frame_age_s": 600}, "Europe/Kyiv", now)
    assert "з 13:00" not in c and "можливо, недоступна" in c
    assert "Кадру немає" in bot.spot_caption(spot(1, "1"), "free", None, "Europe/Kyiv", now)


def test_render_crops_around_zone():
    small = [[0.45, 0.45], [0.55, 0.45], [0.55, 0.55], [0.45, 0.55]]
    out = cv2.imdecode(np.frombuffer(bot.render_spot(jpeg(), small, "free"), np.uint8), cv2.IMREAD_COLOR)
    assert out.shape[:2] == (180, 320)               # мала зона — половина кадру, пропорції збережено
    assert tuple(out[90, 160]) == (128, 128, 128)    # усередині зони — без затемнення
    assert out[5, 5].max() < 100                     # поза зоною — темніше
    with pytest.raises(ValueError):
        bot.render_spot(b"not a jpeg", SQ, "free")
    out = cv2.imdecode(np.frombuffer(bot.render_spot(jpeg(), SQ, "free"), np.uint8), cv2.IMREAD_COLOR)
    assert out.shape[:2] == (216, 384)               # більша зона — утричі більший за неї кроп


def test_denied_user_gets_id(b):
    b.handle(msg("/free", user=555))
    method, params, _ = b.tg.calls[-1]
    assert method == "sendMessage" and "<code>555</code>" in params["text"]
    b.handle({"update_id": 2, "callback_query": {"id": "q", "from": {"id": 555}, "data": "s:1",
                                                 "message": {"chat": {"id": 555}}}})
    assert b.tg.calls[-1][0] == "answerCallbackQuery" and b.tg.calls[-1][1]["text"] == "Доступ закрито"


def test_allowed_group(b):
    b.allowed = {-100}
    b.handle(msg("/free@spot_bot", user=555, chat=-100))
    assert "Вільно" in b.tg.calls[-1][1]["text"]


def test_spot_by_text_sends_photo(b):
    b.frames.save_latest(7, jpeg())
    b.handle(msg("місце 1"))
    method, params, files = b.tg.calls[-1]
    assert method == "sendPhoto" and files["photo"][:2] == b"\xff\xd8"
    assert "Місце 1" in params["caption"] and "Двір" in params["caption"]


def test_spot_without_frame_sends_text(b):
    b.handle(msg("2"))
    method, params, _ = b.tg.calls[-1]
    assert method == "sendMessage" and "Кадру немає" in params["text"]


def test_callback_spot_and_free(b):
    b.frames.save_latest(7, jpeg())
    b.handle({"update_id": 2, "callback_query": {"id": "q", "from": {"id": 100}, "data": "s:1",
                                                 "message": {"chat": {"id": 100}}}})
    assert [c[0] for c in b.tg.calls] == ["answerCallbackQuery", "sendPhoto"]
    b.handle({"update_id": 3, "callback_query": {"id": "q", "from": {"id": 100}, "data": "free",
                                                 "message": {"chat": {"id": 100}}}})
    assert b.tg.calls[-1][0] == "sendMessage" and "Вільно" in b.tg.calls[-1][1]["text"]


def test_unknown_text_and_help(b):
    b.handle(msg("привіт"))
    assert "Не знайшов" in b.tg.calls[-1][1]["text"]
    b.handle(msg(bot.FREE_BUTTON))
    assert "Вільно" in b.tg.calls[-1][1]["text"]
    b.handle(msg("/start"))
    assert b.tg.calls[-1][1]["reply_markup"]["keyboard"][0][0]["text"] == bot.FREE_BUTTON


def test_multipart_encodes_markup_as_json():
    body, ctype = bot._multipart({"chat_id": 1, "reply_markup": {"a": "б"}}, {"photo": b"\xff\xd8x"})
    assert ctype.startswith("multipart/form-data; boundary=")
    assert '{"a": "б"}'.encode() in body and b"\xff\xd8x" in body and b'filename="photo.jpg"' in body


def test_plan_svg_colors_spots_and_counts():
    spots = [dict(spot(1, "1"), code="S1"), dict(spot(2, "2", "occupied"), code="S2"),
             dict(spot(3, "К1-3", kind="ev"), code="K1-3", enabled=False)]
    svg = bot.plan_svg(spots, True)
    assert '<g id="S1" class="free">' in svg and '<g id="S2" class="busy">' in svg
    assert '<g id="K1-3" class="">' in svg            # не відстежується — без стану
    assert '<g id="S5" class="">' in svg              # немає в БД — без стану
    assert ">1<tspan" in svg and "вільних з 2" in svg  # легенда: 1 вільне з 2 відстежуваних
    assert '<g id="S1" class="unknown">' in bot.plan_svg(spots, False)  # воркер не працює — немає даних


def test_plan_command_sends_png(b, monkeypatch):
    monkeypatch.setattr(bot, "plan_png", lambda spots, alive: b"\x89PNGplan")
    for text in ("/plan", bot.PLAN_BUTTON, "план"):
        b.handle(msg(text))
        method, params, files = b.tg.calls[-1]
        assert method == "sendPhoto" and files["photo"] == b"\x89PNGplan" and "Вільно" in params["caption"]
    b.handle({"update_id": 2, "callback_query": {"id": "q", "from": {"id": 100}, "data": "plan",
                                                 "message": {"chat": {"id": 100}}}})
    assert b.tg.calls[-1][0] == "sendPhoto"
    body, _ = bot._multipart({}, {"photo": b"\x89PNGplan"})
    assert b'filename="photo.png"' in body and b"image/png" in body


def test_plan_png_renders():
    try:
        import cairosvg  # noqa: F401  (на Windows без libcairo — OSError, не ImportError)
    except (ImportError, OSError):
        pytest.skip("cairosvg / libcairo недоступні (є в образі)")
    png = bot.plan_png([dict(spot(1, "1"), code="S1")], True)
    img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[:2] == (850 * bot.PLAN_SCALE, 520 * bot.PLAN_SCALE)
