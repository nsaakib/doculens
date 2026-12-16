import argparse
import os
import subprocess
import sys
from threading import Event, Thread

import uvicorn

from . import worker
from .store import Store


def main():
    parser = argparse.ArgumentParser(description="Run DocuLens and its background workers.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=os.getenv("PORT", "8000"), type=int)
    parser.add_argument("--workers", default=os.getenv("DOCULENS_WORKERS", "2"), type=int)
    parser.add_argument("--data", default=os.getenv("DOCULENS_DATA", "data"))
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"} and not os.getenv("DOCULENS_TOKEN"):
        parser.error("Set DOCULENS_TOKEN before listening on a non-loopback interface.")
    if not 0 <= args.workers <= 8:
        parser.error("Choose between 0 and 8 background workers.")
    store = Store(args.data)
    os.environ["DOCULENS_DATA"] = str(store.directory)
    store.close()
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    workers = [subprocess.Popen([sys.executable, "-m", "doculens.worker"], creationflags=flags) for _ in range(args.workers)]
    stop = Event()
    inline = None
    if args.workers == 0:
        # Small hosts: one in-process worker thread shares the API's embedding model and memory.
        inline = Thread(target=worker.main, args=(stop,), daemon=True, name="doculens-worker")
        inline.start()
    try:
        uvicorn.run("doculens.api:app", host=args.host, port=args.port)
    finally:
        stop.set()
        for process in workers:
            process.terminate()
        for process in workers:
            process.wait(timeout=10)
        if inline:
            inline.join(timeout=30)


if __name__ == "__main__":
    main()
