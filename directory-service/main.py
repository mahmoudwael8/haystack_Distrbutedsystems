import json
import os
from datetime import datetime, timezone

import redis
import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from pymongo import MongoClient, ASCENDING
from pymongo.errors import DuplicateKeyError

app = FastAPI(title="Haystack Directory Service")

# ---- Config (Computer A) ----
MONGO_URL = os.getenv("MONGO_URL", "mongodb://localhost:27017/")
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6380"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "3600"))
# Photo Storage Service runs on Computer B -> put its IP here (or set the env var)
STORAGE_SERVICE_URL = os.getenv("STORAGE_SERVICE_URL", "http://192.168.1.50:8000")

mongo_client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=3000)
images_collection = mongo_client["haystack_directory"]["images"]

redis_client = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=0,
    decode_responses=True,
    socket_connect_timeout=3,
)


@app.on_event("startup")
def create_indexes():
    # Fast lookup by image_id + prevents duplicate registration
    try:
        images_collection.create_index([("image_id", ASCENDING)], unique=True)
    except Exception as exc:
        print(f"[directory] could not create index: {exc}")


class ImageMetadata(BaseModel):
    image_id: str
    filename: str
    content_type: str
    size: int
    storage_path: str


def cache_set(image_id: str, data: dict) -> None:
    try:
        redis_client.setex(f"image:{image_id}", CACHE_TTL, json.dumps(data))
    except redis.RedisError:
        pass  # cache is optional; MongoDB stays the source of truth


def cache_get(image_id: str):
    try:
        return redis_client.get(f"image:{image_id}")
    except redis.RedisError:
        return None


def cache_delete(image_id: str) -> None:
    try:
        redis_client.delete(f"image:{image_id}")
    except redis.RedisError:
        pass


@app.get("/health")
def health_check():
    try:
        mongo_client.admin.command("ping")
        mongo_status = "connected"
    except Exception:
        mongo_status = "disconnected"

    try:
        redis_client.ping()
        redis_status = "connected"
    except redis.RedisError:
        redis_status = "disconnected"

    return {
        "status": "healthy",
        "service": "directory",
        "mongodb": mongo_status,
        "redis": redis_status,
    }


@app.post("/directory/register")
def register_image(image: ImageMetadata):
    doc = image.model_dump()
    doc["created_at"] = datetime.now(timezone.utc)

    try:
        images_collection.insert_one(dict(doc))  # copy: insert_one adds _id
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Image already registered")

    doc["created_at"] = doc["created_at"].isoformat()
    cache_set(image.image_id, doc)

    return {"message": "Image registered successfully", "image_id": image.image_id}


@app.get("/directory/{image_id}")
def get_image_metadata(image_id: str):
    # 1) Redis first
    cached = cache_get(image_id)
    if cached:
        return {"source": "Redis Cache", "data": json.loads(cached)}

    # 2) MongoDB on cache miss
    data = images_collection.find_one({"image_id": image_id}, {"_id": 0})
    if data is None:
        raise HTTPException(status_code=404, detail="Image not found in Directory")

    data["created_at"] = data["created_at"].isoformat()

    # 3) Fill the cache
    cache_set(image_id, data)

    return {"source": "MongoDB", "data": data}


def delete_metadata(image_id: str) -> bool:
    """Remove metadata from MongoDB and Redis. True if a record existed."""
    result = images_collection.delete_one({"image_id": image_id})
    cache_delete(image_id)
    return result.deleted_count > 0


@app.delete("/directory/{image_id}")
def delete_image_metadata(image_id: str):
    if not delete_metadata(image_id):
        raise HTTPException(status_code=404, detail="Image not found in Directory")

    return {"message": "Image metadata deleted successfully", "image_id": image_id}


@app.delete("/images/{image_id}")
def delete_image(image_id: str):
    """Delete an image completely: metadata here (Computer A) + file on Storage (Computer B)."""
    # Metadata first: once it is gone the image is unreachable; a leftover file
    # is only wasted space, never a dangling record.
    metadata_existed = delete_metadata(image_id)

    try:
        storage_response = requests.delete(
            f"{STORAGE_SERVICE_URL}/objects/{image_id}", timeout=10
        )
    except requests.exceptions.RequestException:
        raise HTTPException(
            status_code=503,
            detail="Metadata deleted but Storage Service is unreachable; file may remain",
        )

    if storage_response.status_code not in (200, 404):
        raise HTTPException(
            status_code=502,
            detail=f"Metadata deleted but storage returned {storage_response.status_code}",
        )

    if not metadata_existed and storage_response.status_code == 404:
        raise HTTPException(status_code=404, detail="Image not found")

    return {"message": "Image and metadata deleted successfully", "image_id": image_id}
