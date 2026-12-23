import os
from pathlib import Path

# postgresql+psycopg2://USER:PASSWORD@HOST:PORT/DBNAME
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg2://launcher:launcher@localhost:5432/launcher")

# ОБЯЗАТЕЛЬНО поменяйте в продакшене: export SECRET_KEY=$(openssl rand -hex 32)
SECRET_KEY = os.getenv("SECRET_KEY", "CHANGE_ME_TO_LONG_RANDOM_STRING")
JWT_ALGORITHM = "HS256"
TOKEN_EXPIRE_HOURS = int(os.getenv("TOKEN_EXPIRE_HOURS", str(24 * 7)))

# Здесь лежат ZIP-архивы игры и лаунчера: storage/game, storage/launcher
STORAGE_DIR = Path(os.getenv("STORAGE_DIR", "storage"))

# Можно ли игрокам регистрироваться самим (право на игру выдаёт админ)
ALLOW_REGISTRATION = os.getenv("ALLOW_REGISTRATION", "1") == "1"

# Первый администратор (создаётся при старте, если админов ещё нет)
ADMIN_LOGIN = os.getenv("ADMIN_LOGIN", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin12345")

# Размер одного чанка при загрузке релизов из админки (МБ). Должен быть меньше
# лимита прокси: nginx client_max_body_size >= CHUNK_SIZE_MB (по умолчанию в nginx всего 1m!)
CHUNK_SIZE = max(1, min(int(os.getenv("CHUNK_SIZE_MB", "8")), 64)) * 1024 * 1024
