"""Browser navigation can only finish once its intercepted requests resume."""

import asyncio
import json
from types import SimpleNamespace

import aiohttp

from maxwell.sites.browser import _cdp_session


class InterceptedNavigation:
    """Model CDP's response ordering without needing a browser or network."""

    def __init__(self):
        self.inbox = asyncio.Queue()
        self.navigation = None
        self.decisions = {}
        self.late_gate = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        return SimpleNamespace(
            type=aiohttp.WSMsgType.TEXT, data=json.dumps(await self.inbox.get())
        )

    def pause(self, request_id, url):
        self.inbox.put_nowait(
            {
                "method": "Fetch.requestPaused",
                "params": {"requestId": request_id, "request": {"url": url}},
            }
        )

    async def send_str(self, raw):
        command = json.loads(raw)
        method = command["method"]
        if method == "Page.navigate":
            self.navigation = command["id"]
            self.pause("document", command["params"]["url"])
            self.pause("external", "https://other.invalid/resource")
            return  # The browser cannot acknowledge navigation yet.
        if method in {"Fetch.continueRequest", "Fetch.failRequest"}:
            request_id = command["params"]["requestId"]
            if request_id == "late":
                self.late_gate = asyncio.current_task()
                return  # No acknowledgement: cleanup must not leave a waiter.
            self.decisions[request_id] = method
            if len(self.decisions) == 2:
                self.inbox.put_nowait({"id": self.navigation, "result": {}})
                self.inbox.put_nowait({"method": "Page.loadEventFired"})
                self.pause("late", "https://example.test/late")
        self.inbox.put_nowait({"id": command["id"], "result": {}})


def test_navigation_does_not_hold_send_lock_while_waiting_for_request_gate():
    async def run():
        browser = InterceptedNavigation()
        result = await asyncio.wait_for(
            _cdp_session(browser, "https://example.test/", wait=0.1, screenshot=False),
            timeout=2,
        )
        assert browser.decisions == {
            "document": "Fetch.continueRequest",
            "external": "Fetch.failRequest",
        }
        assert result["failed_requests"] == ["blocked https://other.invalid/resource"]
        assert browser.late_gate is not None and browser.late_gate.done()

    asyncio.run(run())
