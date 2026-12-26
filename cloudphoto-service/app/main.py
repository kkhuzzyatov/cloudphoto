from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from uuid6 import uuid7

import storage

META_BUCKET = os.environ.get("META_BUCKET", "")
PHOTOS_BUCKET = os.environ.get("PHOTOS_BUCKET", "")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "").rstrip("/")
MAX_PHOTO_BYTES = 10 * 1024 * 1024
DOWNLOAD_TIMEOUT = 10.0

app = FastAPI()
s3 = None


class AlbumInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class PhotoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    photo: str
    url: str


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


@app.on_event("startup")
def startup() -> None:
    global s3
    if META_BUCKET and PHOTOS_BUCKET and os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("AWS_SECRET_ACCESS_KEY"):
        s3 = storage.make_client()


@app.exception_handler(ApiError)
async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, __: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": {"code": "BAD_REQUEST", "message": "Некорректный запрос"}})


@app.exception_handler(Exception)
async def unknown_error_handler(_: Request, __: Exception) -> JSONResponse:
    return JSONResponse(status_code=500, content={"error": {"code": "INTERNAL_ERROR", "message": "Внутренняя ошибка сервиса"}})


def client():
    if s3 is None:
        raise ApiError(500, "INTERNAL_ERROR", "Object Storage недоступен")
    return s3


def get_album(album_id: str) -> str:
    try:
        return storage.read_text(client(), META_BUCKET, f"albums/{album_id}")
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") in {"NoSuchKey", "404", "NotFound"}:
            raise ApiError(404, "NOT_FOUND", "Альбом не найден") from None
        raise


def public_link(photo_id: str) -> str:
    return f"{PUBLIC_BASE}/photos/{photo_id}"


def validate_public_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError
        host = parsed.hostname.rstrip(".").lower()
        if host in {"localhost", "localhost.localdomain", "metadata.google.internal", "metadata.google"} or host.endswith(".localhost") or host.endswith(".local"):
            raise ValueError
        addresses = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        if not addresses:
            raise ValueError
        for item in addresses:
            ip = ipaddress.ip_address(item[4][0].split("%", 1)[0])
            if not ip.is_global:
                raise ValueError
    except (ValueError, OSError, UnicodeError):
        raise ApiError(400, "BAD_REQUEST", "Некорректный URL") from None


def download_jpeg(url: str) -> bytes:
    current = url
    try:
        with httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=False, trust_env=False) as http:
            for _ in range(6):
                validate_public_url(current)
                with http.stream("GET", current) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ApiError(502, "DOWNLOAD_FAILED", "Не удалось скачать изображение")
                        current = str(response.url.join(location))
                        continue
                    if response.status_code < 200 or response.status_code >= 300:
                        raise ApiError(502, "DOWNLOAD_FAILED", "Не удалось скачать изображение")
                    if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
                        raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Файл должен быть изображением JPEG")
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > MAX_PHOTO_BYTES:
                            raise ApiError(400, "BAD_REQUEST", "Файл слишком большой")
                        chunks.append(chunk)
                    return b"".join(chunks)
            raise ApiError(502, "DOWNLOAD_FAILED", "Слишком много перенаправлений")
    except ApiError:
        raise
    except (httpx.HTTPError, OSError):
        raise ApiError(502, "DOWNLOAD_FAILED", "Не удалось скачать изображение") from None


@app.post("/albums", status_code=201)
def create_album(payload: AlbumInput):
    album_id = str(uuid7())
    client().put_object(Bucket=META_BUCKET, Key=f"albums/{album_id}", Body=payload.name.encode("utf-8"))
    return {"id": album_id, "name": payload.name}


@app.get("/albums")
def list_albums():
    albums = []
    for item in storage.objects(client(), META_BUCKET, "albums/"):
        album_id = item["Key"][len("albums/"):]
        if album_id:
            albums.append({"id": album_id, "name": storage.read_text(client(), META_BUCKET, item["Key"])})
    albums.sort(key=lambda album: album["name"])
    return {"albums": albums}


@app.post("/albums/{album_id}/photos", status_code=201)
def add_photo(album_id: str, payload: PhotoInput):
    get_album(album_id)
    data = download_jpeg(payload.url)
    photo_id = str(uuid7())
    client().put_object(Bucket=PHOTOS_BUCKET, Key=f"photos/{photo_id}", Body=data, ContentType="image/jpeg")
    try:
        client().put_object(Bucket=META_BUCKET, Key=f"photos/{album_id}/{photo_id}", Body=payload.photo.encode("utf-8"))
    except Exception:
        try:
            client().delete_object(Bucket=PHOTOS_BUCKET, Key=f"photos/{photo_id}")
        finally:
            raise
    return {"id": photo_id, "name": payload.photo, "link": public_link(photo_id)}


@app.get("/albums/{album_id}/photos")
def list_photos(album_id: str):
    name = get_album(album_id)
    prefix = f"photos/{album_id}/"
    photos = []
    for item in storage.objects(client(), META_BUCKET, prefix):
        photo_id = item["Key"][len(prefix):]
        if photo_id:
            photos.append({"id": photo_id, "name": storage.read_text(client(), META_BUCKET, item["Key"]), "link": public_link(photo_id)})
    photos.sort(key=lambda photo: photo["name"])
    return {"id": album_id, "name": name, "photos": photos}


@app.delete("/albums/{album_id}/photos/{photo_id}", status_code=204)
def delete_photo(album_id: str, photo_id: str):
    get_album(album_id)
    try:
        storage.read_text(client(), META_BUCKET, f"photos/{album_id}/{photo_id}")
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") in {"NoSuchKey", "404", "NotFound"}:
            raise ApiError(404, "NOT_FOUND", "Фотография не найдена") from None
        raise
    client().delete_object(Bucket=PHOTOS_BUCKET, Key=f"photos/{photo_id}")
    client().delete_object(Bucket=META_BUCKET, Key=f"photos/{album_id}/{photo_id}")
    return Response(status_code=204)


@app.delete("/albums/{album_id}", status_code=204)
def delete_album(album_id: str):
    get_album(album_id)
    prefix = f"photos/{album_id}/"
    ids = [item["Key"][len(prefix):] for item in storage.objects(client(), META_BUCKET, prefix) if item["Key"] != prefix]
    storage.delete_keys(client(), PHOTOS_BUCKET, [f"photos/{photo_id}" for photo_id in ids])
    storage.delete_keys(client(), META_BUCKET, [f"photos/{album_id}/{photo_id}" for photo_id in ids])
    client().delete_object(Bucket=META_BUCKET, Key=f"albums/{album_id}")
    return Response(status_code=204)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
