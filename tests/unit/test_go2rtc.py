from occupancy.camera.go2rtc import plan_sync, sync


def test_plan_sync_touches_only_managed_streams():
    desired = {"cam_1": "rtsp://a/1", "cam_2": "rtsp://a/2-new", "cam_3": "rtsp://a/3"}
    actual = {"cam_1": "rtsp://a/1", "cam_2": "rtsp://a/2-old", "cam_9": "rtsp://a/9", "fake": "exec:..."}
    put, delete = plan_sync(desired, actual)
    assert put == ["cam_2", "cam_3"]          # змінена адреса і нова камера; cam_1 не чіпаємо
    assert delete == ["cam_9"]                # видалена з БД; службовий «fake» лишається


class FakeGo2rtc:
    def __init__(self, streams):
        self.s, self.calls = dict(streams), []

    def streams(self):
        return dict(self.s)

    def put_stream(self, name, src):
        assert name not in self.s, "go2rtc PUT не замінює джерело — спершу DELETE"
        self.calls.append(("put", name)); self.s[name] = src

    def delete_stream(self, name):
        self.calls.append(("delete", name)); self.s.pop(name)


def test_sync_recreates_changed_stream():
    g = FakeGo2rtc({"cam_2": "rtsp://old", "cam_9": "rtsp://x"})
    sync(g, {"cam_2": "rtsp://new", "cam_3": "rtsp://three"})
    assert g.s == {"cam_2": "rtsp://new", "cam_3": "rtsp://three"}
    sync(g, {"cam_2": "rtsp://new", "cam_3": "rtsp://three"})  # повторна звірка — нічого не робить
    assert g.calls.count(("put", "cam_2")) == 1
