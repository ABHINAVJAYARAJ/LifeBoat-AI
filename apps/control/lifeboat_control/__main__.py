import os

import uvicorn

from .app import create_app

if __name__ == "__main__":
    host = os.environ.get("LIFEBOAT_HOST", "127.0.0.1")
    uvicorn.run(create_app(), host=host, port=int(os.environ.get("LIFEBOAT_PORT", "8000")))
