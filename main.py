import hashlib
import json
import mimetypes
import re
import shutil
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import (APIRouter, Depends, FastAPI, File, Form, Header, HTTPException, Query,
                     Request, UploadFile)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import config
from db import Base, News, Release, SessionLocal, User, engine, get_db
from schemas import (AdminUserCreate, AdminUserUpdate, Credentials, ReleaseOut,
                     NewsOut, TokenOut, UploadInit, UserOut)
from security import (check_download_ticket, create_download_ticket, create_token,
                      get_current_user, hash_password, require_admin, require_owner,
                      verify_password)

PRODUCTS = ("game", "launcher", "installer")  # installer — файл для скачивания с сайта (exe/msi/zip…)
INSTALLER_EXTS = {".zip", ".exe", ".msi", ".dmg", ".deb", ".appimage", ".7z"}
VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}$")


def version_key(v: str) -> tuple:
    parts = [int(p) for p in v.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def latest_release(db: Session, product: str) -> Release | None:
    rels = db.scalars(select(Release).where(Release.product == product)).all()
    return max(rels, key=lambda r: version_key(r.version), default=None)


def release_file(rel: Release) -> FileResponse:
    path = config.STORAGE_DIR / rel.product / rel.filename
    if not path.is_file():
        raise HTTPException(404, "Файл релиза отсутствует в хранилище")
    return FileResponse(path, media_type="application/octet-stream",
                        filename=f"{rel.product}-{rel.version}{path.suffix}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    for p in (*PRODUCTS, "news", "tmp"):
        (config.STORAGE_DIR / p).mkdir(parents=True, exist_ok=True)
    for d in (config.STORAGE_DIR / "tmp").iterdir():  # чистим брошенные загрузки
        if time.time() - d.stat().st_mtime > STALE_UPLOAD_SECONDS:
            shutil.rmtree(d, ignore_errors=True)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if not db.scalar(select(User).where(User.is_admin.is_(True))):
            login = config.ADMIN_LOGIN.lower()
            user = db.scalar(select(User).where(User.login == login))
            if user is None:
                user = User(login=login, password_hash=hash_password(config.ADMIN_PASSWORD))
                db.add(user)
            user.is_admin = True
            user.owns_game = True
            db.commit()
    yield


app = FastAPI(title="Game Launcher Server", lifespan=lifespan)


# ───────────── Авторизация ─────────────
@app.post("/api/auth/register", response_model=TokenOut, status_code=201)
def register(data: Credentials, db: Session = Depends(get_db)):
    if not config.ALLOW_REGISTRATION:
        raise HTTPException(403, "Регистрация отключена")
    login = data.login.lower()
    if db.scalar(select(User).where(User.login == login)):
        raise HTTPException(409, "Такой логин уже занят")
    user = User(login=login, password_hash=hash_password(data.password))
    db.add(user)
    db.commit()
    db.refresh(user)
    return TokenOut(access_token=create_token(user))


@app.post("/api/auth/login", response_model=TokenOut)
def login(data: Credentials, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.login == data.login.lower()))
    if user is None or not verify_password(data.password, user.password_hash):
        raise HTTPException(401, "Неверный логин или пароль")
    return TokenOut(access_token=create_token(user))


@app.get("/api/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


# ───────────── Лаунчер (публично, чтобы обновиться до входа) ─────────────
@app.get("/api/launcher/latest", response_model=ReleaseOut)
def launcher_latest(db: Session = Depends(get_db)):
    rel = latest_release(db, "launcher")
    if rel is None:
        raise HTTPException(404, "Релизов лаунчера нет")
    return rel


@app.get("/api/launcher/download/{release_id}")
def launcher_download(release_id: int, db: Session = Depends(get_db)):
    rel = db.get(Release, release_id)
    if rel is None or rel.product != "launcher":
        raise HTTPException(404, "Релиз не найден")
    return release_file(rel)


# ───────────── Игра (только владельцам) ─────────────
@app.get("/api/game/latest", response_model=ReleaseOut)
def game_latest(_: User = Depends(require_owner), db: Session = Depends(get_db)):
    rel = latest_release(db, "game")
    if rel is None:
        raise HTTPException(404, "Релизов игры пока нет")
    return rel


@app.get("/api/game/download/{release_id}")
def game_download(release_id: int, _: User = Depends(require_owner), db: Session = Depends(get_db)):
    rel = db.get(Release, release_id)
    if rel is None or rel.product != "game":
        raise HTTPException(404, "Релиз не найден")
    return release_file(rel)


# ───────────── Сайт: скачивание лаунчера (только после регистрации) ─────────────
def site_release(db: Session) -> Release | None:
    return latest_release(db, "installer") or latest_release(db, "launcher")


@app.get("/api/site/download-info", response_model=ReleaseOut)
def site_download_info(_: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rel = site_release(db)
    if rel is None:
        raise HTTPException(404, "Файл лаунчера ещё не загружен")
    return rel


@app.post("/api/site/download-ticket")
def site_download_ticket(user: User = Depends(get_current_user)):
    return {"ticket": create_download_ticket(user)}


@app.get("/api/site/download")
def site_download(ticket: str, db: Session = Depends(get_db)):
    check_download_ticket(ticket, db)
    rel = site_release(db)
    if rel is None:
        raise HTTPException(404, "Файл лаунчера ещё не загружен")
    return release_file(rel)


# ───────────── Новости (публично) ─────────────
@app.get("/api/news", response_model=list[NewsOut])
def news_list(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
              db: Session = Depends(get_db)):
    q = (select(News).where(News.published.is_(True))
         .order_by(News.created_at.desc()).limit(limit).offset(offset))
    return db.scalars(q).all()


@app.get("/api/news/{news_id}", response_model=NewsOut)
def news_get(news_id: int, db: Session = Depends(get_db)):
    n = db.get(News, news_id)
    if n is None or not n.published:
        raise HTTPException(404, "Новость не найдена")
    return n


@app.get("/api/news/{news_id}/image")
def news_image(news_id: int, db: Session = Depends(get_db)):
    n = db.get(News, news_id)
    if n is None or not n.published or not n.image:
        raise HTTPException(404, "Нет изображения")
    path = config.STORAGE_DIR / "news" / n.image
    if not path.is_file():
        raise HTTPException(404, "Нет изображения")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                        headers={"Cache-Control": "public, max-age=3600"})


# ───────────── Админка ─────────────
admin = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


@admin.get("/releases", response_model=list[ReleaseOut])
def list_releases(db: Session = Depends(get_db)):
    return db.scalars(select(Release).order_by(Release.id.desc())).all()


@admin.post("/releases", response_model=ReleaseOut, status_code=201)
def upload_release(
    product: str = Form(...),
    version: str = Form(...),
    notes: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    if product not in PRODUCTS:
        raise HTTPException(400, "product должен быть game, launcher или installer")
    if not VERSION_RE.match(version):
        raise HTTPException(400, "Версия должна иметь вид 1.2.3")
    if db.scalar(select(Release).where(Release.product == product, Release.version == version)):
        raise HTTPException(409, "Такая версия уже загружена")

    dest_dir = config.STORAGE_DIR / product
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = ".zip"
    if product == "installer":
        ext = Path(file.filename or "").suffix.lower()
        if ext not in INSTALLER_EXTS:
            raise HTTPException(400, "Допустимые форматы установщика: " + ", ".join(sorted(INSTALLER_EXTS)))
    stored_name = f"{version}-{uuid.uuid4().hex[:8]}{ext}"
    dest = dest_dir / stored_name
    sha, size = hashlib.sha256(), 0
    try:
        with open(dest, "wb") as out:
            while chunk := file.file.read(1024 * 1024):
                out.write(chunk)
                sha.update(chunk)
                size += len(chunk)
        if product != "installer" and not zipfile.is_zipfile(dest):
            raise HTTPException(400, "Файл должен быть ZIP-архивом")
        rel = Release(product=product, version=version, notes=notes, filename=stored_name,
                      size=size, sha256=sha.hexdigest())
        db.add(rel)
        db.commit()
        db.refresh(rel)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return rel


@admin.delete("/releases/{release_id}", status_code=204)
def delete_release(release_id: int, db: Session = Depends(get_db)):
    rel = db.get(Release, release_id)
    if rel is None:
        raise HTTPException(404, "Релиз не найден")
    (config.STORAGE_DIR / rel.product / rel.filename).unlink(missing_ok=True)
    db.delete(rel)
    db.commit()


@admin.get("/users", response_model=list[UserOut])
def list_users(db: Session = Depends(get_db)):
    return db.scalars(select(User).order_by(User.id)).all()


@admin.post("/users", response_model=UserOut, status_code=201)
def create_user(data: AdminUserCreate, db: Session = Depends(get_db)):
    login = data.login.lower()
    if db.scalar(select(User).where(func.lower(User.login) == login)):
        raise HTTPException(409, "Такой логин уже занят")
    user = User(login=login, password_hash=hash_password(data.password),
                owns_game=data.owns_game, is_admin=data.is_admin)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@admin.patch("/users/{user_id}", response_model=UserOut)
def update_user(user_id: int, data: AdminUserUpdate, me: User = Depends(require_admin),
                db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Пользователь не найден")
    if data.owns_game is not None:
        user.owns_game = data.owns_game
    if data.is_admin is not None:
        if user.id == me.id and not data.is_admin:
            raise HTTPException(400, "Нельзя снять админку с самого себя")
        user.is_admin = data.is_admin
    if data.password:
        user.password_hash = hash_password(data.password)
    db.commit()
    db.refresh(user)
    return user


@admin.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: int, me: User = Depends(require_admin), db: Session = Depends(get_db)):
    if user_id == me.id:
        raise HTTPException(400, "Нельзя удалить самого себя")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Пользователь не найден")
    db.delete(user)
    db.commit()


# ───────────── Загрузка релизов чанками (с докачкой) ─────────────
# 1) POST /uploads → upload_id, chunk_size, какие чанки уже есть
# 2) PUT /uploads/{id}/chunks/{i} → сырое тело чанка (можно в любом порядке и повторно)
# 3) POST /uploads/{id}/complete → сервер склеивает чанки, проверяет SHA-256 и создаёт релиз
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
STALE_UPLOAD_SECONDS = 3 * 24 * 3600


def _check_release(db: Session, product: str, version: str, filename: str) -> str:
    """Проверяет product/version/имя файла и возвращает расширение итогового файла."""
    if product not in PRODUCTS:
        raise HTTPException(400, "product должен быть game, launcher или installer")
    if not VERSION_RE.match(version):
        raise HTTPException(400, "Версия должна иметь вид 1.2.3")
    if db.scalar(select(Release).where(Release.product == product, Release.version == version)):
        raise HTTPException(409, "Такая версия уже загружена")
    if product != "installer":
        return ".zip"
    ext = Path(filename).suffix.lower()
    if ext not in INSTALLER_EXTS:
        raise HTTPException(400, "Допустимые форматы установщика: " + ", ".join(sorted(INSTALLER_EXTS)))
    return ext


def _upload_dir(upload_id: str) -> Path:
    d = config.STORAGE_DIR / "tmp" / upload_id
    if not UPLOAD_ID_RE.match(upload_id) or not (d / "meta.json").is_file():
        raise HTTPException(404, "Сессия загрузки не найдена")
    return d


def _load_meta(d: Path) -> dict:
    return json.loads((d / "meta.json").read_text(encoding="utf-8"))


def _upload_status(d: Path, meta: dict) -> dict:
    received = sorted(int(p.stem) for p in d.glob("*.part"))
    return {"upload_id": d.name, "chunk_size": meta["chunk_size"],
            "total_chunks": meta["total_chunks"], "received": received}


@admin.post("/uploads")
def init_upload(data: UploadInit, db: Session = Depends(get_db)):
    ext = _check_release(db, data.product, data.version, data.filename)
    tmp = config.STORAGE_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    sha = data.sha256.lower() if data.sha256 else None
    same = {"product": data.product, "version": data.version, "size": data.size, "sha256": sha}
    for d in tmp.iterdir():  # та же загрузка уже начата → продолжаем (докачка после обрыва)
        try:
            meta = _load_meta(d)
        except (OSError, ValueError):
            continue
        if all(meta.get(k) == v for k, v in same.items()):
            return _upload_status(d, meta)
    chunk = config.CHUNK_SIZE
    meta = {**same, "notes": data.notes, "filename": data.filename, "ext": ext, "chunk_size": chunk,
            "total_chunks": -(-data.size // chunk)}
    d = tmp / uuid.uuid4().hex
    d.mkdir()
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return _upload_status(d, meta)


@admin.get("/uploads/{upload_id}")
def upload_status(upload_id: str):
    d = _upload_dir(upload_id)
    return _upload_status(d, _load_meta(d))


@admin.put("/uploads/{upload_id}/chunks/{index}")
async def put_chunk(upload_id: str, index: int, request: Request,
                    x_chunk_sha256: str | None = Header(None)):
    d = _upload_dir(upload_id)
    meta = _load_meta(d)
    total, cs = meta["total_chunks"], meta["chunk_size"]
    if not 0 <= index < total:
        raise HTTPException(400, "Неверный номер чанка")
    expected = cs if index < total - 1 else meta["size"] - cs * (total - 1)
    data = await request.body()
    if len(data) != expected:
        raise HTTPException(400, f"Размер чанка {len(data)} Б, ожидалось {expected} Б")
    if x_chunk_sha256 and hashlib.sha256(data).hexdigest() != x_chunk_sha256.lower():
        raise HTTPException(400, "Чанк повреждён при передаче, отправьте его заново")

    def write():  # пишем во временный файл и переименовываем → .part всегда целый
        tmp = d / f"{index:06d}.tmp"
        tmp.write_bytes(data)
        tmp.replace(d / f"{index:06d}.part")

    await run_in_threadpool(write)
    return {"index": index}


@admin.post("/uploads/{upload_id}/complete", response_model=ReleaseOut, status_code=201)
def complete_upload(upload_id: str, db: Session = Depends(get_db)):
    d = _upload_dir(upload_id)
    meta = _load_meta(d)
    total = meta["total_chunks"]
    missing = [i for i in range(total) if not (d / f"{i:06d}.part").is_file()]
    if missing:
        raise HTTPException(409, f"Не хватает чанков: {len(missing)} из {total}")
    _check_release(db, meta["product"], meta["version"], meta["filename"])  # версию могли занять

    dest_dir = config.STORAGE_DIR / meta["product"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{meta['version']}-{uuid.uuid4().hex[:8]}{meta['ext']}"
    dest = dest_dir / stored_name
    sha, size = hashlib.sha256(), 0
    try:
        with open(dest, "wb") as out:  # склейка чанков по порядку
            for i in range(total):
                with open(d / f"{i:06d}.part", "rb") as part:
                    while buf := part.read(1024 * 1024):
                        out.write(buf)
                        sha.update(buf)
                        size += len(buf)
        if size != meta["size"] or (meta["sha256"] and sha.hexdigest() != meta["sha256"]):
            shutil.rmtree(d, ignore_errors=True)  # данные испорчены, начинать заново
            raise HTTPException(400, "Контрольная сумма не совпала. Загрузите файл заново.")
        if meta["product"] != "installer" and not zipfile.is_zipfile(dest):
            shutil.rmtree(d, ignore_errors=True)
            raise HTTPException(400, "Файл должен быть ZIP-архивом")
        rel = Release(product=meta["product"], version=meta["version"], notes=meta["notes"],
                      filename=stored_name, size=size, sha256=sha.hexdigest())
        db.add(rel)
        db.commit()
        db.refresh(rel)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    shutil.rmtree(d, ignore_errors=True)
    return rel


@admin.delete("/uploads/{upload_id}", status_code=204)
def abort_upload(upload_id: str):
    shutil.rmtree(_upload_dir(upload_id), ignore_errors=True)


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_IMAGE = 5 * 1024 * 1024


def save_image(file: UploadFile) -> str:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in IMAGE_EXTS:
        raise HTTPException(400, "Баннер: png, jpg, webp или gif")
    data = file.file.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise HTTPException(413, "Баннер больше 5 МБ")
    name = f"{uuid.uuid4().hex}{ext}"
    (config.STORAGE_DIR / "news" / name).write_bytes(data)
    return name


def drop_image(name: str | None):
    if name:
        (config.STORAGE_DIR / "news" / name).unlink(missing_ok=True)


@admin.get("/news", response_model=list[NewsOut])
def admin_news_list(db: Session = Depends(get_db)):
    return db.scalars(select(News).order_by(News.created_at.desc())).all()


@admin.post("/news", response_model=NewsOut, status_code=201)
def create_news(title: str = Form(...), body: str = Form(""), tag: str = Form("Новости"),
                published: bool = Form(True), image: UploadFile | None = File(None),
                db: Session = Depends(get_db)):
    if not title.strip():
        raise HTTPException(400, "Нужен заголовок")
    img = save_image(image) if image and image.filename else None
    n = News(title=title.strip()[:200], body=body, tag=tag.strip()[:32] or "Новости",
             published=published, image=img)
    db.add(n)
    db.commit()
    db.refresh(n)
    return n


@admin.put("/news/{news_id}", response_model=NewsOut)
def update_news(news_id: int, title: str = Form(...), body: str = Form(""), tag: str = Form("Новости"),
                published: bool = Form(True), remove_image: bool = Form(False),
                image: UploadFile | None = File(None), db: Session = Depends(get_db)):
    n = db.get(News, news_id)
    if n is None:
        raise HTTPException(404, "Новость не найдена")
    if not title.strip():
        raise HTTPException(400, "Нужен заголовок")
    if image and image.filename:
        new_img = save_image(image)
        drop_image(n.image)
        n.image = new_img
    elif remove_image:
        drop_image(n.image)
        n.image = None
    n.title, n.body, n.published = title.strip()[:200], body, published
    n.tag = tag.strip()[:32] or "Новости"
    db.commit()
    db.refresh(n)
    return n


@admin.delete("/news/{news_id}", status_code=204)
def delete_news(news_id: int, db: Session = Depends(get_db)):
    n = db.get(News, news_id)
    if n is None:
        raise HTTPException(404, "Новость не найдена")
    drop_image(n.image)
    db.delete(n)
    db.commit()


app.include_router(admin)

# Сайт (server/site/index.html) — монтируем последним, чтобы он не перекрывал /api и /docs
app.mount("/", StaticFiles(directory=Path(__file__).parent / "site", html=True), name="site")
