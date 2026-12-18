"""Desktop composition of the REST API and built React UI on a single origin."""
import argparse
import socket
import sys
import threading
from pathlib import Path

import uvicorn
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from app.ai.classification import Classification
from app.api.cache import Database, Scope
from app.api.commands import current_results
from app.database.models import Comment, Issue
from app.main import app


@app.get("/workspace/repositories/{repository_id}/classifications")
def classifications(scope: Scope, session: Database) -> dict[int, Classification]:
    """Return the newest non-stale classification per issue in a single snapshot."""
    rows = list(session.scalars(select(Issue).filter_by(**scope)))
    comments: dict[int, list[str | None]] = {}
    for row in session.scalars(select(Comment).filter_by(**scope).order_by(Comment.created_at, Comment.id)):
        comments.setdefault(row.issue_id, []).append(row.body)
    results = current_results(session, scope, rows, comments)
    return {row.number: results[row.id] for row in rows if row.id in results}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--desktop", action="store_true")
    parser.add_argument("--ui", type=Path, default=Path(__file__).resolve().parents[1] / "frontend" / "dist")
    args = parser.parse_args()
    if (args.ui / "index.html").is_file():
        app.mount("/ui", StaticFiles(directory=args.ui, html=True), name="ui")
    elif args.desktop:
        parser.error("Build the frontend before starting the desktop app.")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, access_log=False,
                                           loop="asyncio", http="h11", ws="none", lifespan="on"))
    if not args.desktop:
        server.run()
        return

    def stop_on_eof() -> None:
        sys.stdin.buffer.read(1)
        server.should_exit = True

    # The inherited pipe closes on normal exit and if Electron crashes.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        print(f"PORT={listener.getsockname()[1]}", flush=True)
        threading.Thread(target=stop_on_eof, daemon=True).start()
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
