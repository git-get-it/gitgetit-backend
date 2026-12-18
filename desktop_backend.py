"""Loopback-only desktop entry point for source and PyInstaller builds."""
import multiprocessing

import uvicorn


def main() -> None:
    from app.main import app

    uvicorn.run(app, host="127.0.0.1", port=8000, workers=1,
                loop="asyncio", http="h11", ws="none", lifespan="on")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
