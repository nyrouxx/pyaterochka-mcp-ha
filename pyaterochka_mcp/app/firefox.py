"""Firefox's loopback WebDriver BiDi adapter."""

import asyncio
import json
from contextlib import suppress
from itertools import count

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from browser import Browser, BrowserError, FETCH_SCRIPT, SITE


class BiDiSession:
    def __init__(self, socket):
        self.socket = socket
        self.ids = count(1)
        self.pending = {}
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for data in self.socket:
                message = json.loads(data)
                future = self.pending.get(message.get("id"))
                if future is None or future.done():
                    continue
                if message.get("type") == "error":
                    future.set_exception(BrowserError("Firefox could not run the requested operation."))
                else:
                    future.set_result(message["result"])
        except (KeyError, ValueError, WebSocketException):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(BrowserError("Firefox closed the browser connection."))

    async def call(self, method, **params):
        if self.reader.done():
            raise BrowserError("Firefox closed the browser connection.")
        command_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.pending[command_id] = future
        try:
            await self.socket.send(json.dumps({"id": command_id, "method": method, "params": params}))
            return await future
        finally:
            self.pending.pop(command_id)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def close(self):
        await self.socket.close()
        await self.reader


class Firefox(Browser):
    engine = "firefox"
    name = "Firefox"

    def __init__(self):
        super().__init__()
        self._session = None

    def command(self):
        return (
            "firefox", "--new-instance", "--no-remote", "--profile", "/data/firefox",
            "--remote-debugging-port", "9222", SITE,
        )

    async def _start(self):
        await super()._start()
        try:
            await self._start_session()
        except (OSError, TimeoutError, WebSocketException):
            raise BrowserError("Firefox did not open its local WebDriver session.") from None

    async def _start_session(self):
        async with asyncio.timeout(25):
            while True:
                try:
                    socket = await connect(
                        "ws://127.0.0.1:9222/session", proxy=None, open_timeout=2,
                        close_timeout=1, max_size=3_000_000,
                    )
                    break
                except OSError:
                    if self._processes[-1].returncode is not None:
                        raise
                    await asyncio.sleep(.2)
            session = BiDiSession(socket)
            try:
                # Firefox creates the session before its first window is ready.
                await session.call("session.new", capabilities={})
            except BaseException:
                await session.close()
                raise
            self._session = session

    def _active_session(self):
        if self._session is None:
            raise BrowserError("Firefox is still starting.")
        if self._session.reader.done():
            # Firefox keeps the BiDi session after a lost socket. The shared
            # supervisor loop restarts our browser process and opens a new one.
            with suppress(ProcessLookupError):
                self._processes[-1].terminate()
            raise BrowserError("Firefox is restoring its browser connection.")
        return self._session

    async def _stop(self):
        session, self._session = self._session, None
        try:
            if session:
                try:
                    with suppress(BrowserError, OSError, TimeoutError, WebSocketException):
                        async with asyncio.timeout(2):
                            await session.call("session.end")
                finally:
                    await session.close()
        finally:
            await super()._stop()

    async def _site_tabs(self):
        async with asyncio.timeout(4):
            session = self._active_session()
            tree = await session.call("browsingContext.getTree", maxDepth=0)
            return [tab["context"] for tab in tree["contexts"] if tab["url"].startswith(SITE)]

    async def _open_or_activate(self, tab):
        async with asyncio.timeout(8):
            session = self._active_session()
            if tab:
                await session.call("browsingContext.activate", context=tab)
            else:
                created = await session.call("browsingContext.create", type="tab")
                await session.call("browsingContext.navigate", context=created["context"], url=SITE, wait="none")

    async def _run_script(self, tab, args):
        session = self._active_session()
        evaluation = await session.call(
            "script.callFunction",
            functionDeclaration=f"async (payload) => JSON.stringify(await ({FETCH_SCRIPT})(JSON.parse(payload)))",
            target={"context": tab, "sandbox": "pyaterochka"},
            arguments=[{"type": "string", "value": json.dumps(args)}],
            awaitPromise=True,
        )
        if evaluation.get("type") != "success":
            raise BrowserError("Firefox could not execute the 5ka.ru request.")
        return json.loads(evaluation["result"]["value"])
