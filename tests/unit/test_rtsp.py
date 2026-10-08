import pytest

from occupancy.camera.probe import explain
from occupancy.camera.rtsp import mask_url, scrub, validate_rtsp_url
from occupancy.secretbox import SecretBox


def test_validate_accepts_rtsp_only():
    url = "rtsp://admin:p%23ss@192.168.1.10:554/Streaming/Channels/101"
    assert validate_rtsp_url(f"  {url} ") == url
    assert validate_rtsp_url("rtsps://cam.local/live")
    # exec:/ffmpeg: у go2rtc запускають команди на сервері — суворо заборонено
    for bad in ("exec:ffmpeg -i x", "ffmpeg:rtsp://x", "http://cam/x.mjpg", "file:///etc/passwd", "",
                "rtsp://", "rtsp://cam/x#backchannel=1", "rtsp://cam/a b", "rtsp://cam:99999/x", "rtsp://cam:abc/x"):
        with pytest.raises(ValueError):
            validate_rtsp_url(bad)


def test_mask_and_scrub_hide_password():
    url = "rtsp://admin:S3cret!@10.0.0.5:554/stream1"
    assert mask_url(url) == "rtsp://admin:***@10.0.0.5:554/stream1"
    assert mask_url("rtsp://10.0.0.5/s") == "rtsp://10.0.0.5/s"
    msg = f"[rtsp @ 0x1] method DESCRIBE failed: 401 Unauthorized {url} S3cret!"
    out = scrub(msg, url)
    assert "S3cret" not in out and "admin:***@10.0.0.5" in out


def test_ffmpeg_errors_explained():
    assert "пароль" in explain("method DESCRIBE failed: 401 Unauthorized")
    assert "шлях" in explain("method DESCRIBE failed: 404 Not Found")
    assert "порт" in explain("Connection refused")
    assert explain("something odd") is None


def test_secretbox_roundtrip():
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    box = SecretBox(key)
    token = box.encrypt("rtsp://a:b@c/d")
    assert "rtsp" not in token and box.decrypt(token) == "rtsp://a:b@c/d"
    with pytest.raises(RuntimeError):
        SecretBox(Fernet.generate_key().decode()).decrypt(token)  # інший ключ
    with pytest.raises(RuntimeError):
        SecretBox("")
    with pytest.raises(RuntimeError):
        SecretBox("not-a-key")
