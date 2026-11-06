import asyncio
import selectors
import sys

import uvicorn

if __name__ == "__main__":
    config = uvicorn.Config(
        "services.api.main:app",
        host="127.0.0.1",
        port=8000,
    )
    if sys.platform == "win32":
        config.get_loop_factory = lambda: lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())
    server = uvicorn.Server(config)
    server.run()
