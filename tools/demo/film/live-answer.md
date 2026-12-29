# The live answer behind the film

Asked on https://fastpilot.olaheavy.dev on 29 Dec 2026, about 12:42 UTC: "How do I handle large file uploads in FastAPI without running out of memory?" Copied from the page as plain text. The film ([design](../../../docs/superpowers/specs/2026-12-29-fastpilot-film-design.md)) shows [1], [2] and [5].

```text
Accept the upload as UploadFile, not bytes. UploadFile uses a spooled file: it stays in memory up to a limit, then moves to disk, making it more suitable for large files. It also exposes a file-like object and async interface. [1]

from fastapi import FastAPI, UploadFile

app = FastAPI()

@app.post("/upload")
async def upload(file: UploadFile):
    return {"filename": file.filename}

Set a request-body limit so FastAPI stops reading oversized requests and returns HTTP 413 if the response has not started. You can set limits at the app, router, or path-operation level; the limit counts the entire request body, including multipart overhead, form fields, and all files. [2]

from fastapi import APIRouter, FastAPI, UploadFile

app = FastAPI(max_body_size=1 * 1024 * 1024)
uploads = APIRouter(prefix="/uploads", max_body_size=100 * 1024 * 1024)

@uploads.post("/")
def upload(file: UploadFile):
    return {"filename": file.filename, "size": file.size}

@uploads.post("/small", max_body_size=10 * 1024 * 1024)
def small_upload(file: UploadFile):
    return {"filename": file.filename, "size": file.size}

app.include_router(uploads)

Here, /uploads/ uses the router’s 100 MiB limit, while /uploads/small overrides it with 10 MiB. FastAPI counts bytes even when the body arrives in chunks without a Content-Length header. [2]

Avoid reading the whole file into memory to save it. For a synchronous endpoint, copy the file-like object to the destination instead of calling file.file.read() and writing all the returned bytes at once. This shutil.copyfileobj() approach comes from a FastAPI discussion, not the official docs. [5]

import shutil
from pathlib import Path

from fastapi import FastAPI, UploadFile

app = FastAPI()

@app.post("/upload")
def upload(file: UploadFile):
    destination = Path("/path/to") / file.filename
    try:
        with destination.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    finally:
        file.file.close()

    return {"filename": file.filename}

If you need to enforce a file-specific limit while copying, count bytes as you process chunks and stop once the limit is exceeded. A chunk-counting implementation was shared in a GitHub issue; use the official max_body_size setting as the request-body limit rather than relying only on a Content-Length check. [2][3]

from fastapi import FastAPI, HTTPException, UploadFile
from starlette import status

app = FastAPI(max_body_size=50 * 1024 * 1024)

@app.post("/upload")
def upload(file: UploadFile):
    max_file_size = 40 * 1024 * 1024
    total = 0

    try:
        with open("/path/to/uploaded-file", "wb") as destination:
            for chunk in file.file:
                total += len(chunk)
                if total > max_file_size:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="Too large",
                    )
                destination.write(chunk)
    finally:
        file.file.close()

    return {"filename": file.filename}

Don’t assume await file.read(...) streams bytes from the client as they arrive. A FastAPI GitHub issue discussion notes that multipart parsing may finish before the path operation runs, so reading UploadFile in the endpoint is not necessarily a way to report live upload progress. [6]

Sources (10)

[1] Tutorial › Request Files ROUTING · 0.90

## File Parameters with `UploadFile` Define a file parameter with a type of `UploadFile`: ``` from typing import Annotated from fastapi import FastAPI, File, UploadFile app = FastAPI() @app.post(…

[2] Advanced › Request Body Limits VALIDATION · 0.89

# Request Body Limits AI coding agents Use the official FastAPI skill for your installed version. Install it from your project directory: ``` uvx library-skills ``` See [Develop with AI](../../ai-…

[3] GitHub Issue #362 ROUTING · 0.86

### ac3d912 (2019-08-11) @tiangolo This would be a great addition to the base package ### dmontagu (2019-08-11) For what it's worth, both [nginx](https://stackoverflow.com/questions/28476643/defaul…

[4] GitHub Discussion #8209 ROUTING · 0.84

### dmontagu (2019-10-16) @classywhetten FastAPI has almost no custom logic related to `UploadFile` -- most of it is coming from starlette. So if you want a "save" wrapper or a better example of usag…

[5] GitHub Discussion #8209 ROUTING · 0.84

# Is this the correct way to save an uploaded file ? **Discussion #8209** · category: Questions · answered: yes · [https://github.com/fastapi/fastapi/discussions/8209](https://github.com/fastapi/fast…

[6] GitHub Issue #2578 ROUTING · 0.83

### dfroger (2020-12-30) I my application, the user can upload a large file, for example `70MB`, by POSTing to an URL. The FastAPI function (the one decorated with `@app.post`) do a `await file.read(…

[7] GitHub Discussion #8209 ROUTING · 0.83

### wshayes (2019-10-21) Sounds also like a good plugin opportunity. Is there a good pattern for plugins published? I’ve been thinking about creating a plugin for my project that I’m reusing in mul…

[8] GitHub Discussion #16339 VALIDATION · 0.83

### Key Verification Notes 1. **Short-circuits before model parsing**: Oversized requests immediately receive HTTP `413 Content Too Large` from `RequestBodyLimitMiddleware`, preventing high memory usa…

[9] GitHub Issue #362 ROUTING · 0.83

# Strategies for limiting upload file size **Issue #362** · state: closed · labels: question, question-migrate · [https://github.com/fastapi/fastapi/issues/362](https://github.com/fastapi/fastapi/iss…

[10] GitHub Issue #362 ROUTING · 0.82

### jd-solanki (2021-08-26) @tiangolo What is the equivalent code of your above code snippet using [aiofiles](https://github.com/Tinche/aiofiles) package? I noticed there is `aiofiles.tempfile.Tempo…

13.4s · 10 sources
```
