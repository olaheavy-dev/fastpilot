"""FastPilot's corpus: fetch the sources, build the documents, index them.

The sources are the FastAPI docs (``sources/docs_html.py``), the Full Stack FastAPI Template
(``sources/template.py``) and GitHub threads (``sources/github.py``); ``build.py`` turns the
processed files into Haystack documents and ``index.py`` writes them to Qdrant.
"""

import app  # noqa: F401  (telemetry off before any Haystack import, #64; keep this the first import)
