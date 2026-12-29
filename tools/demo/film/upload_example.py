"""Written by FastPilot's Agent on the live site, 29 Dec 2026, for the film (tools/demo/film_take.py). Only a blank line was removed."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

MAX_UPLOAD_BYTES = 64


class UploadTooLarge(Exception):
    pass


class CountBytesAsReceived:
    """Count request-body bytes cumulatively as the ASGI app receives them."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") != "/upload"
        ):
            await self.app(scope, receive, send)
            return

        received_bytes = 0
        buffered_response = []

        async def counting_receive():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                # [3] describes enforcing a body limit by counting bytes read,
                # including when a request body arrives in multiple chunks.
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.max_bytes:
                    raise UploadTooLarge
            return message

        async def buffer_send(message):
            # Buffer the response so an oversized request cannot leak a 200
            # (or an internal error response) before the 413 is sent.
            buffered_response.append(message)

        try:
            await self.app(scope, counting_receive, buffer_send)
        except UploadTooLarge:
            response = JSONResponse(
                status_code=413,
                content={"detail": f"Maximum upload size is {self.max_bytes} bytes"},
            )
            await response(scope, receive, send)
            return

        for message in buffered_response:
            await send(message)


api = FastAPI()


@api.post("/upload")
async def upload(request: Request):
    # Consume the request stream; the middleware counts each received chunk.
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
    return {"received_bytes": total}


app = CountBytesAsReceived(api, max_bytes=MAX_UPLOAD_BYTES)


if __name__ == "__main__":
    valid_upload = b"x" * MAX_UPLOAD_BYTES
    oversized_upload = b"x" * (MAX_UPLOAD_BYTES + 1)

    with TestClient(app) as client:
        valid_response = client.post(
            "/upload",
            content=valid_upload,
            headers={"content-type": "application/octet-stream"},
        )
        print("Valid:", valid_response.status_code, valid_response.json())
        assert valid_response.status_code == 200
        assert valid_response.json() == {"received_bytes": len(valid_upload)}

        invalid_response = client.post(
            "/upload",
            content=oversized_upload,
            headers={"content-type": "application/octet-stream"},
        )
        print("Oversized:", invalid_response.status_code, invalid_response.json())
        assert invalid_response.status_code == 413
        assert invalid_response.json() == {
            "detail": f"Maximum upload size is {MAX_UPLOAD_BYTES} bytes"
        }
