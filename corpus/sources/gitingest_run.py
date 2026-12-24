"""Run Gitingest in a process of its own: a JSON request on stdin, a JSON answer in the file named by ``argv[1]``.

``template.write_overview`` starts this file; nothing imports it. Importing Gitingest replaces the whole process's
logging with one that prints every library's messages, and local values, to stderr. The refresh's logs are public,
so that must not happen in the refresh's own process.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    answer = Path(sys.argv[1])
    try:
        from gitingest import ingest

        request = json.load(sys.stdin)
        result = ingest(
            request["source"],
            max_file_size=request["max_file_size"],
            include_patterns=set(request["include_patterns"]),
            exclude_patterns=set(request["exclude_patterns"]),
        )
    except Exception as error:  # noqa: BLE001 (the type only: the message can hold a path or text)
        answer.write_text(json.dumps({"error": type(error).__name__}), encoding="utf-8")
        return 1
    answer.write_text(json.dumps({"result": list(result)}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
