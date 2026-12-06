import os

import requests
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import Response

app = FastAPI(title="Haystack Request Handler")

# ---- Config ----
# Directory runs on Computer A, Storage runs on Computer B.
DIRECTORY_URL = os.getenv("DIRECTORY_URL", "http://127.0.0.1:8001")
STORAGE_URL = os.getenv("STORAGE_URL", "http://192.168.1.50:8000")  # <-- Computer B IP


def call(method: str, url: str, timeout: int = 30, **kwargs) -> requests.Response:
    """HTTP call to another service; turns network failures into 503."""
    try:
        return requests.request(method, url, timeout=timeout, **kwargs)
    except requests.exceptions.RequestException as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Service unreachable: {url} ({type(exc).__name__})",
        )


@app.get("/health")
def health():
    status = {"status": "healthy", "service": "request-handler"}
    for name, url in (("directory", DIRECTORY_URL), ("storage", STORAGE_URL)):
        try:
            r = requests.get(f"{url}/health", timeout=3)
            status[name] = r.json() if r.status_code == 200 else f"HTTP {r.status_code}"
        except requests.exceptions.RequestException:
            status[name] = "unreachable"
    return status


@app.post("/upload")
async def upload_image(file: UploadFile = File(...)):
    content = await file.read()

    # 1) Store the bytes on Computer B
    storage_response = call(
        "POST",
        f"{STORAGE_URL}/objects",
        timeout=60,
        files={"file": (file.filename, content, file.content_type)},
    )
    if storage_response.status_code != 200:
        raise HTTPException(
            status_code=storage_response.status_code,
            detail=f"Storage upload failed: {storage_response.text}",
        )
    image_data = storage_response.json()

    # 2) Register metadata in the Directory. If this fails, roll back the file
    #    so we never keep an orphan photo with no metadata.
    try:
        directory_response = call(
            "POST", f"{DIRECTORY_URL}/directory/register", json=image_data
        )
        ok = directory_response.status_code == 200
    except HTTPException:
        ok = False
        directory_response = None

    if not ok:
        try:
            requests.delete(f"{STORAGE_URL}/objects/{image_data['image_id']}", timeout=10)
        except requests.exceptions.RequestException:
            pass
        raise HTTPException(
            status_code=502,
            detail="Directory registration failed; upload rolled back",
        )

    return {
        "message": "Image uploaded successfully",
        "image_id": image_data["image_id"],
        "directory": directory_response.json(),
    }


@app.get("/images/{image_id}")
def retrieve_image(image_id: str):
    # 1) Metadata (Directory: Redis -> MongoDB)
    directory_response = call("GET", f"{DIRECTORY_URL}/directory/{image_id}")
    if directory_response.status_code == 404:
        raise HTTPException(status_code=404, detail="Image not found in Directory")
    if directory_response.status_code != 200:
        raise HTTPException(status_code=502, detail="Directory lookup failed")

    body = directory_response.json()
    metadata = body["data"]

    # 2) Bytes (Storage: Redis -> disk)
    storage_response = call("GET", f"{STORAGE_URL}/objects/{image_id}", timeout=60)
    if storage_response.status_code == 404:
        raise HTTPException(status_code=404, detail="Image file missing in Storage")
    if storage_response.status_code != 200:
        raise HTTPException(status_code=502, detail="Image retrieval failed")

    return Response(
        content=storage_response.content,
        media_type=metadata["content_type"],
        headers={
            "X-Directory-Source": body["source"],
            "X-Storage-Cache": storage_response.headers.get("X-Cache", "UNKNOWN"),
        },
    )


@app.delete("/images/{image_id}")
def delete_image(image_id: str):
    # Delete metadata FIRST: once it is gone the image is unreachable, and a
    # leftover file is only wasted space instead of a dangling record.
    directory_response = call("DELETE", f"{DIRECTORY_URL}/directory/{image_id}")
    storage_response = call("DELETE", f"{STORAGE_URL}/objects/{image_id}")

    dir_code, sto_code = directory_response.status_code, storage_response.status_code

    if dir_code == 404 and sto_code == 404:
        raise HTTPException(status_code=404, detail="Image not found")
    if dir_code not in (200, 404) or sto_code not in (200, 404):
        raise HTTPException(
            status_code=502,
            detail=f"Partial delete (directory={dir_code}, storage={sto_code})",
        )

    return {"message": "Image and metadata deleted successfully", "image_id": image_id}
