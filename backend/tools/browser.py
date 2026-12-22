"""Playwright Chromium browser wrapper with shared launch/context config."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    CDPSession,
    Page,
    Playwright,
    async_playwright,
)

from backend.tools.models import ToolError


@dataclass(frozen=True)
class BrowserContextConfig:
    """Single shared browser configuration used identically by both the health probe and runs."""

    launch_args: tuple[str, ...] = ("--disable-blink-features=AutomationControlled",)
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
    viewport: dict[str, int] = field(default_factory=lambda: {"width": 1280, "height": 800})
    locale: str = "en-US"
    timezone_id: str = "UTC"


DEFAULT_BROWSER_CONFIG = BrowserContextConfig()


class BrowserSession:
    """Manages a single Playwright browser context, page, and CDP session."""

    def __init__(
        self,
        *,
        headless: bool = True,
        config: BrowserContextConfig = DEFAULT_BROWSER_CONFIG,
        viewport: dict[str, int] | None = None,
        storage_state: dict[str, Any] | None = None,
    ) -> None:
        self._headless = headless
        self.config = config
        self._viewport = viewport if viewport is not None else dict(config.viewport)
        self._storage_state = storage_state
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._cdp: CDPSession | None = None

    @property
    def page(self) -> Page:
        if self._page is None:
            raise ToolError("Browser session is not started. Call start() first.")
        return self._page

    @property
    def cdp(self) -> CDPSession:
        if self._cdp is None:
            raise ToolError("CDP session is not started. Call start() first.")
        return self._cdp

    async def start(self) -> None:
        if self._page is not None:
            return
        try:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=self._headless,
                args=list(self.config.launch_args),
            )
            ctx_kwargs: dict[str, Any] = {
                "viewport": self._viewport,
                "user_agent": self.config.user_agent,
                "locale": self.config.locale,
                "timezone_id": self.config.timezone_id,
            }
            if self._storage_state is not None:
                ctx_kwargs["storage_state"] = self._storage_state
            self._context = await self._browser.new_context(**ctx_kwargs)
            self._page = await self._context.new_page()
            self._cdp = await self._context.new_cdp_session(self._page)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._cdp is not None:
            try:
                await self._cdp.detach()
            except Exception:
                pass
            self._cdp = None
        if self._context is not None:
            await self._context.close()
            self._context = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    async def __aenter__(self) -> BrowserSession:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def get_full_ax_tree(self) -> list[dict[str, Any]]:
        result = await self.cdp.send("Accessibility.getFullAXTree")
        return list(result.get("nodes") or [])

    async def resolve_backend_node_object_id(self, backend_node_id: int) -> str:
        resolved = await self.cdp.send("DOM.resolveNode", {"backendNodeId": backend_node_id})
        obj = resolved.get("object") or {}
        object_id = obj.get("objectId")
        if not object_id:
            raise ToolError(f"Could not resolve DOM node for backendNodeId={backend_node_id}")
        return str(object_id)

    async def call_on_backend_node(
        self,
        backend_node_id: int,
        function_declaration: str,
        args: list[Any] | None = None,
    ) -> Any:
        object_id = await self.resolve_backend_node_object_id(backend_node_id)
        try:
            call_args = [{"value": a} for a in (args or [])]
            res = await self._cdp.send(  # type: ignore[union-attr]
                "Runtime.callFunctionOn",
                {
                    "objectId": object_id,
                    "functionDeclaration": function_declaration,
                    "arguments": call_args,
                    "returnByValue": True,
                },
            )
            if res.get("exceptionDetails"):
                detail = res["exceptionDetails"].get("text", "DOM execution failed")
                raise ToolError(f"DOM call failed: {detail}")
            return (res.get("result") or {}).get("value")
        finally:
            try:
                await self.cdp.send("Runtime.releaseObject", {"objectId": object_id})
            except Exception:
                pass

    async def export_storage_state(self) -> dict[str, Any]:
        if self._context is None:
            raise ToolError("Browser session is not started.")
        return dict(await self._context.storage_state())
