import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

import config
from db import User, get_db

_bearer = HTTPBearer(auto_error=False)
_ITERATIONS = 200_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


def create_token(user: User) -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=config.TOKEN_EXPIRE_HOURS)
    return jwt.encode({"sub": str(user.id), "exp": exp}, config.SECRET_KEY, algorithm=config.JWT_ALGORITHM)


def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    if creds is None:
        raise HTTPException(401, "Требуется авторизация")
    try:
        payload = jwt.decode(creds.credentials, config.SECRET_KEY, algorithms=[config.JWT_ALGORITHM])
        user = db.get(User, int(payload["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(401, "Недействительный токен")
    if user is None:
        raise HTTPException(401, "Пользователь не найден")
    return user  # права читаются из БД на каждый запрос → отзыв доступа действует сразу


def require_owner(user: User = Depends(get_current_user)) -> User:
    if not user.owns_game:
        raise HTTPException(403, "У вас нет права на эту игру")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "Нужны права администратора")
    return user


# Одноразовый короткий билет для скачивания с сайта (ссылку нельзя открыть с заголовком Authorization)
def create_download_ticket(user: User) -> str:
    exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    return jwt.encode({"sub": str(user.id), "purpose": "download", "exp": exp},
                      config.SECRET_KEY, algorithm=config.JWT_ALGORITHM)


def check_download_ticket(ticket: str, db: Session) -> User:
    try:
        payload = jwt.decode(ticket, config.SECRET_KEY, algorithms=[config.JWT_ALGORITHM])
        if payload.get("purpose") != "download":
            raise ValueError
        user = db.get(User, int(payload["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(401, "Ссылка устарела. Нажмите «Скачать» ещё раз.")
    if user is None:
        raise HTTPException(401, "Пользователь не найден")
    return user
