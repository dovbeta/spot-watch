"""Користувачі порталу: хешування паролів, токени сесій, обмеження спроб входу та CLI.

Паролі — scrypt зі стандартної бібліотеки (без нових залежностей). Сесія — випадковий токен у
HttpOnly-cookie; у БД зберігається лише його SHA-256.

CLI (у контейнері):  docker compose exec api python -m occupancy.auth add-user admin --role admin
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import re
import secrets
import sys
import threading
import time
from collections import defaultdict, deque

ROLES = ("viewer", "operator", "admin")  # за зростанням прав
ROLE_LABELS = {"viewer": "перегляд", "operator": "оператор", "admin": "адміністратор"}
USERNAME_RX = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
MIN_PASSWORD_LEN = 8

_N, _R, _P, _DKLEN = 2 ** 14, 8, 1, 32


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        want = base64.b64decode(dk)
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt),
                             n=int(n), r=int(r), p=int(p), dklen=len(want))
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError):
        return False


# Хеш для «неіснуючого користувача»: перевірка займає стільки ж часу, логіни не вгадати за затримкою.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def check_login(user: dict | None, password: str) -> bool:
    if not user:
        verify_password(password, _DUMMY_HASH)
        return False
    return verify_password(password, user["password_hash"]) and not user.get("disabled")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()


def role_at_least(role: str | None, need: str) -> bool:
    return role in ROLES and ROLES.index(role) >= ROLES.index(need)


def normalize_username(username: str) -> str:
    return (username or "").strip().lower()


def validate_username(username: str) -> str:
    u = normalize_username(username)
    if not USERNAME_RX.fullmatch(u):
        raise ValueError("Логін: 2–32 символи, латинські літери, цифри, «.», «_», «-»")
    return u


def validate_password(password: str) -> str:
    if len(password or "") < MIN_PASSWORD_LEN:
        raise ValueError(f"Пароль має бути щонайменше {MIN_PASSWORD_LEN} символів")
    if len(password) > 256:
        raise ValueError("Пароль задовгий")
    return password


def validate_role(role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"Роль: одна з {', '.join(ROLES)}")
    return role


class LoginThrottle:
    """Обмеження перебору паролів (у пам'яті процесу API): не більше max_fails невдалих
    спроб за window_s — окремо для пари «IP + логін» і, з більшим запасом, для IP загалом."""

    def __init__(self, max_fails: int = 5, window_s: int = 900, per_ip_factor: int = 4):
        self.max_fails, self.window_s, self.per_ip = max_fails, window_s, max_fails * per_ip_factor
        self._fails: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> deque:
        q = self._fails[key]
        while q and q[0] < now - self.window_s:
            q.popleft()
        return q

    def retry_after(self, ip: str, username: str) -> int:
        """0 — можна пробувати; інакше — через скільки секунд."""
        now = time.time()
        with self._lock:
            waits = []
            for key, limit in ((f"{ip}|{username}", self.max_fails), (ip, self.per_ip)):
                q = self._recent(key, now)
                if len(q) >= limit:
                    waits.append(int(q[0] + self.window_s - now) + 1)
            return max(waits, default=0)

    def failed(self, ip: str, username: str) -> None:
        now = time.time()
        with self._lock:
            self._fails[f"{ip}|{username}"].append(now)
            self._fails[ip].append(now)
            if len(self._fails) > 10000:  # не даємо словнику рости безмежно
                for k in [k for k, q in self._fails.items() if not q or q[-1] < now - self.window_s]:
                    del self._fails[k]

    def succeeded(self, ip: str, username: str) -> None:
        with self._lock:
            self._fails.pop(f"{ip}|{username}", None)


# ---------- CLI ----------
def _ask_password(args) -> str:
    if args.password_stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
    else:
        pw = getpass.getpass("Пароль: ")
        if getpass.getpass("Ще раз: ") != pw:
            raise SystemExit("Паролі не збігаються")
    try:
        return validate_password(pw)
    except ValueError as e:
        raise SystemExit(str(e))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m occupancy.auth", description="Користувачі порталу")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-user", help="створити користувача")
    a.add_argument("username")
    a.add_argument("--role", default="viewer", choices=ROLES)
    a.add_argument("--name", help="ім'я для відображення")
    a.add_argument("--password-stdin", action="store_true", help="прочитати пароль зі stdin")
    p = sub.add_parser("passwd", help="змінити пароль (і завершити всі сесії)")
    p.add_argument("username")
    p.add_argument("--password-stdin", action="store_true")
    for name, hlp in (("disable", "заблокувати"), ("enable", "розблокувати")):
        sub.add_parser(name, help=hlp).add_argument("username")
    r = sub.add_parser("set-role", help="змінити роль")
    r.add_argument("username")
    r.add_argument("role", choices=ROLES)
    sub.add_parser("list", help="список користувачів")
    args = ap.parse_args(argv)

    from occupancy.config import load_config
    from occupancy.store.repo import Repo
    repo = Repo(load_config()["database_url"], max_size=1)
    try:
        if args.cmd == "list":
            for u in repo.list_users():
                print(f"{u['username']:<20} {u['role']:<9} {'ЗАБЛОКОВАНО' if u['disabled'] else 'активний':<12}"
                      f" вхід: {u['last_login_at'] or '—'}  {u['display_name'] or ''}")
            return
        try:
            username = validate_username(args.username)
        except ValueError as e:
            raise SystemExit(str(e))
        if args.cmd == "add-user":
            if repo.get_user_auth(username):
                raise SystemExit(f"Користувач {username} вже існує")
            repo.create_user(username, hash_password(_ask_password(args)), args.role, args.name)
            print(f"Створено {username} ({args.role})")
            return
        u = repo.get_user_auth(username)
        if not u:
            raise SystemExit(f"Користувача {username} не знайдено")
        if args.cmd == "passwd":
            repo.update_user(u["id"], password_hash=hash_password(_ask_password(args)))
            repo.delete_user_sessions(u["id"])
        elif args.cmd in ("disable", "enable"):
            repo.update_user(u["id"], disabled=args.cmd == "disable")
            if args.cmd == "disable":
                repo.delete_user_sessions(u["id"])
        elif args.cmd == "set-role":
            repo.update_user(u["id"], role=args.role)
        print("Готово")
    finally:
        repo.close()


if __name__ == "__main__":
    main()
