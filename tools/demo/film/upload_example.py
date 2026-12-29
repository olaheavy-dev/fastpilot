"""A stand-in for the film's Agent scene, checked in the sandbox on 29 Dec 2026. A real Agent run replaces it."""

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

app = FastAPI()
LIMIT = 1_000_000

@app.post("/upload")
async def upload(request: Request):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > LIMIT:
            raise HTTPException(413)
    return {"bytes": size}

c = TestClient(app)
good = c.post("/upload", content=b"x" * 500_000)
bad = c.post("/upload", content=b"x" * 1_000_001)
print(good.status_code, good.json())
print(bad.status_code)
assert good.status_code == 200 and bad.status_code == 413
