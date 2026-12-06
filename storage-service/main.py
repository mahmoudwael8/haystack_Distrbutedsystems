import os
from pathlib import Path
from uuid import UUID, uuid4

import redis
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import Response

app = FastAPI(title="Haystack Photo Storage Service")

# ---- Config (Computer B) ----
STORAGE_DIR = Path(
    os.getenv("STORAGE_DIR", Path(__file__).resolve().parent.parent / "storage-data")
)
STORAGE_DIR.mkdir(parents=True, exist_ok=True)

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")  # photo cache is on the same machine
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))

redis_client = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=0,
    decode_responses=False,
    socket_connect_timeout=3,
)


# ---------- helpers: Redis failures must never break the service ----------
def cache_get(key: str):
    try:
        return redis_client.get(key)
    except redis.RedisError:
        return None


def cache_set(key: str, value: bytes) -> None:
    try:
        redis_client.setex(key, CACHE_TTL, value)
    except redis.RedisError:
        pass


def cache_delete(key: str) -> None:
    try:
        redis_client.delete(key)
    except redis.RedisError:
        pass


def count(counter: str) -> None:
    try:
        redis_client.incr(counter)
    except redis.RedisError:
        pass


def image_path(image_id: str) -> Path:
    """Only accept valid UUIDs (blocks path tricks like '..')."""
    try:
        UUID(image_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Image not found")
    return STORAGE_DIR / image_id


# ---------- endpoints ----------
@app.get("/health")
def health_check():
    try:
        redis_client.ping()
        redis_status = "connected"
    except redis.RedisError:
        redis_status = "disconnected"
    return {"status": "healthy", "service": "photo-storage", "redis": redis_status}


@app.post("/objects")
async def upload_image(file: UploadFile = File(...)):
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are allowed")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty image file")

    image_id = str(uuid4())
    file_path = STORAGE_DIR / image_id

    # Cache-aside: write to disk only. The cache is filled on the first read.
    with open(file_path, "wb") as image_file:
        image_file.write(content)

    return {
        "image_id": image_id,
        "filename": file.filename,
        "content_type": file.content_type,
        "size": len(content),
        "storage_path": str(file_path),
    }


@app.get("/objects/{image_id}")
def retrieve_image(image_id: str):
    file_path = image_path(image_id)
    cache_key = f"photo:{image_id}"

    cached = cache_get(cache_key)
    if cached is not None:
        count("cache:hits")
        return Response(
            content=cached,
            media_type="application/octet-stream",
            headers={"X-Cache": "HIT"},
        )

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")

    count("cache:misses")
    with open(file_path, "rb") as image_file:
        content = image_file.read()

    cache_set(cache_key, content)

    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"X-Cache": "MISS"},
    )


@app.delete("/objects/{image_id}")
def delete_image(image_id: str):
    file_path = image_path(image_id)

    # Always evict the cache, even if the file is already gone
    cache_delete(f"photo:{image_id}")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")

    file_path.unlink()
    return {"message": "Image deleted successfully", "image_id": image_id}


@app.get("/cache/stats")
def cache_stats():
    try:
        hits = int(redis_client.get("cache:hits") or 0)
        misses = int(redis_client.get("cache:misses") or 0)
    except redis.RedisError:
        raise HTTPException(status_code=503, detail="Redis is unavailable")

    total = hits + misses
    return {
        "cache_hits": hits,
        "cache_misses": misses,
        "total_requests": total,
        "hit_rate_percent": round(hits / total * 100, 2) if total else 0,
    }


# ---- demo helpers: force a cache MISS / reset counters ----
@app.delete("/cache/{image_id}")
def evict_from_cache(image_id: str):
    image_path(image_id)
    cache_delete(f"photo:{image_id}")
    return {"message": "Evicted from photo cache", "image_id": image_id}


@app.post("/cache/stats/reset")
def reset_stats():
    try:
        redis_client.delete("cache:hits", "cache:misses")
    except redis.RedisError:
        raise HTTPException(status_code=503, detail="Redis is unavailable")
    return {"message": "Cache statistics reset"}
