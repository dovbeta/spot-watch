"""Шифрування секретів у БД (RTSP-адреси з паролями камер) ключем SECRET_KEY з оточення.

Новий ключ:  python -m occupancy.secretbox
Ключ не зберігається в БД: дамп/бекап бази без .env паролів камер не розкриває.
Втрата ключа = камери доведеться перезберегти з новими адресами.
"""
from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, key: str | None = None):
        key = key if key is not None else os.environ.get("SECRET_KEY", "")
        if not key:
            raise RuntimeError("SECRET_KEY не задано (див. .env.example; згенерувати: python -m occupancy.secretbox)")
        try:
            self._f = Fernet(key.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            raise RuntimeError("SECRET_KEY некоректний: потрібен ключ Fernet (python -m occupancy.secretbox)")

    def encrypt(self, plain: str) -> str:
        return self._f.encrypt(plain.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._f.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken:
            raise RuntimeError("Не вдалося розшифрувати адресу камери: SECRET_KEY змінено? Перезбережіть камеру")


if __name__ == "__main__":
    print(Fernet.generate_key().decode("ascii"))
