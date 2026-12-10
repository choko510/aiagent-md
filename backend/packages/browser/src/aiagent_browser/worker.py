"""Only this worker imports/owns Playwright BrowserContext and Page objects."""

from __future__ import annotations

import asyncio
import contextlib
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlsplit

from .contracts import BrowserError, BrowserTarget, FormInput, PrivacyInspection, RawCaptureResult, TabSummary
from .lifecycle_manager import BrowserCapacityError, OnDemandBrowserManager
from .live_observe import safe_origin_of

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Locator, Page, Playwright, Route


@dataclass(slots=True)
class _PrivateTab:
    tab_id: str
    page: Page
    page_generation: int = 1
    logical_url: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass(slots=True)
class _PrivatePage:
    context: BrowserContext
    page: Page
    tabs: dict[str, _PrivateTab] = field(default_factory=dict)
    active_tab_id: str = "tab-1"
    next_tab_seq: int = 2


_PRIVACY_DOM_INSPECT_JS = """() => {
  const result = {
    reason: null,
    title: String(document.title || '').slice(0, 120),
    scrollX: Math.round(window.scrollX || 0),
    scrollY: Math.round(window.scrollY || 0),
    innerWidth: Math.round(window.innerWidth || 0),
    innerHeight: Math.round(window.innerHeight || 0),
    elementCount: 0,
    textLen: 0,
  };
  const sensitiveAttrRe = /\\b(?:otp|2fa|mfa|totp|passcode|password|cvv|cvc|card[-_ ]?number|credit[-_ ]?card|verification[-_ ]?code)\\b/i;
  const checkNode = (root) => {
    if (!root || typeof root.querySelectorAll !== 'function') return;
    const all = root.querySelectorAll('*');
    result.elementCount += all.length;
    for (const el of all) {
      const tag = (el.tagName || '').toLowerCase();
      if (tag === 'canvas' || tag === 'video' || tag === 'object' || tag === 'embed') {
        result.reason = result.reason || 'UNINSPECTABLE_MEDIA';
        return;
      }
      if (el.getAttribute && (el.getAttribute('data-drm') === 'true')) {
        result.reason = result.reason || 'UNINSPECTABLE_MEDIA';
        return;
      }
      if (el.getAttribute && (el.getAttribute('data-auth-wall') === 'true' || el.getAttribute('data-sensitive') === 'true' || el.getAttribute('data-private') === 'true')) {
        result.reason = result.reason || 'AUTH_WALL';
        return;
      }
      if (el.getAttribute && el.getAttribute('data-captcha') === 'true') {
        result.reason = result.reason || 'CAPTCHA';
        return;
      }
      if (el.classList && (el.classList.contains('g-recaptcha') || el.classList.contains('cf-turnstile') || el.classList.contains('h-captcha'))) {
        result.reason = result.reason || 'CAPTCHA';
        return;
      }
      if (tag === 'iframe') {
        const src = String(el.getAttribute('src') || '').toLowerCase();
        if (src.includes('recaptcha') || src.includes('hcaptcha') || src.includes('turnstile')) {
          result.reason = result.reason || 'CAPTCHA';
          return;
        }
      }
      if (tag === 'input' || tag === 'textarea') {
        const typ = String(el.getAttribute('type') || '').toLowerCase();
        if (typ === 'password') {
          result.reason = result.reason || 'PASSWORD_FIELD';
          return;
        }
        if (typ === 'file') {
          result.reason = result.reason || 'FILE_INPUT';
          return;
        }
        const ac = String(el.getAttribute('autocomplete') || '').toLowerCase();
        if (ac.includes('password')) {
          result.reason = result.reason || 'PASSWORD_FIELD';
          return;
        }
        if (ac.includes('one-time-code')) {
          result.reason = result.reason || 'OTP_FIELD';
          return;
        }
        if (ac.includes('cc-')) {
          result.reason = result.reason || 'PAYMENT_FIELD';
          return;
        }
        const hint = [
          el.getAttribute('name') || '',
          el.getAttribute('id') || '',
          el.getAttribute('aria-label') || '',
          el.getAttribute('placeholder') || '',
        ].join(' ');
        if (sensitiveAttrRe.test(hint)) {
          result.reason = result.reason || 'SENSITIVE_FIELD';
          return;
        }
      }
      if (el.shadowRoot) {
        checkNode(el.shadowRoot);
        if (result.reason) return;
      }
    }
  };
  try {
    checkNode(document);
    result.textLen = document.body ? String(document.body.innerText || '').length : 0;
  } catch (_err) {
    result.reason = 'INDETERMINATE';
  }
  return result;
}"""


def _resolve_dev_chromium_executable(default_executable: str | None) -> str | None:
    """In non-production profiles, locate an installed ms-playwright Chromium revision if Playwright's default is absent."""
    if default_executable and Path(default_executable).is_file():
        return None
    if os.environ.get("AIAGENT_PROFILE", "development").strip().lower() == "production":
        return None
    cache_roots: list[Path] = []
    if (env_cache := os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()) and env_cache != "0":
        cache_roots.append(Path(env_cache))
    if default_executable:
        with_parents = Path(default_executable).parents
        if len(with_parents) >= 3:
            cache_roots.append(with_parents[2])
    if local_app := os.environ.get("LOCALAPPDATA", "").strip():
        cache_roots.append(Path(local_app) / "ms-playwright")
    cache_roots.append(Path.home() / ".cache" / "ms-playwright")

    rel_candidates = (
        "chrome-headless-shell-win64/chrome-headless-shell.exe",
        "chrome-win64/chrome.exe",
        "chrome-linux/chrome",
        "chrome-headless-shell-linux64/chrome-headless-shell",
        "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    )
    for root in cache_roots:
        if not root.is_dir():
            continue
        for prefix in ("chromium_headless_shell-", "chromium-"):
            dirs = sorted((d for d in root.glob(f"{prefix}*") if d.is_dir()), reverse=True)
            for d in dirs:
                for rel in rel_candidates:
                    cand = d / rel
                    if cand.is_file():
                        return str(cand)
    return None


class PlaywrightBrowserWorker:
    """Offline fixture renderer, not a production egress transport or privileged CDP broker."""

    def __init__(
        self,
        *,
        executable_path: str | None = None,
        lifecycle_manager: OnDemandBrowserManager | None = None,
        idle_timeout_s: float | None = None,
        max_sessions: int | None = None,
        auto_shutdown_when_idle: bool = True,
    ) -> None:
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._pages: dict[str, _PrivatePage] = {}
        self._session_scopes: dict[str, tuple[str, str, str]] = {}
        self._lock = asyncio.Lock()
        env_exec = os.environ.get("AIAGENT_BROWSER_CHROMIUM_EXECUTABLE", "").strip()
        self._executable_path = executable_path if executable_path is not None else (env_exec or None)
        self._lifecycle = (
            lifecycle_manager
            if lifecycle_manager is not None
            else OnDemandBrowserManager.from_env(
                idle_timeout_s=idle_timeout_s,
                max_sessions=max_sessions,
                default_max_sessions=8,
            )
        )
        self._auto_shutdown_when_idle = auto_shutdown_when_idle
        self._reaper_task: asyncio.Task[None] | None = None

    async def _browser_or_start(self) -> Browser:
        # Import remains private so callers never obtain Page/CDP handles.
        from playwright.async_api import async_playwright

        if self._browser is not None and self._browser.is_connected():
            return self._browser
        if self._browser is not None or self._playwright is not None:
            # A crashed CDP connection is discarded; no storage state is restored.
            await self._shutdown_browser()
        try:
            self._playwright = await async_playwright().start()
            # No --no-sandbox fallback. An unsandboxed browser is NOT an acceptable production profile.
            launch_kwargs: dict[str, Any] = {"headless": True, "chromium_sandbox": True}
            exec_path = self._executable_path
            if exec_path is None:
                exec_path = _resolve_dev_chromium_executable(self._playwright.chromium.executable_path)
            if exec_path:
                launch_kwargs["executable_path"] = exec_path
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        except Exception as exc:
            await self._shutdown_browser()
            raise BrowserError("BROWSER_START_BLOCKED") from exc
        return self._browser

    async def start(
        self,
        session_id: str,
        *,
        storage_state: dict[str, Any] | None = None,
        allow_js: bool = False,
        tenant_id: str = "default",
        user_id: str = "default",
        task_id: str = "default",
    ) -> None:
        async with self._lock:
            if session_id in self._pages:
                raise BrowserError("DUPLICATE_SESSION")
            try:
                self._lifecycle.acquire(
                    session_id=session_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    task_id=task_id,
                )
            except BrowserCapacityError as exc:
                raise BrowserError("BROWSER_CAPACITY_EXCEEDED") from exc
            except PermissionError as exc:
                raise BrowserError("SESSION_ISOLATION_DENIED") from exc
            try:
                browser = await self._browser_or_start()
            except BaseException:
                self._lifecycle.close_session(session_id)
                if self._auto_shutdown_when_idle and not self._pages:
                    await self._shutdown_browser()
                raise
            context: BrowserContext | None = None
            try:
                ctx_kwargs: dict[str, Any] = {
                    "java_script_enabled": allow_js,
                    "service_workers": "block",
                    "accept_downloads": False,
                    "permissions": [],
                    "viewport": {"width": 1280, "height": 720},
                }
                if storage_state is not None:
                    ctx_kwargs["storage_state"] = storage_state
                context = await browser.new_context(**ctx_kwargs)

                # Nothing inside the browser may open a raw socket bypassing the gateway/SSRF layer.
                async def reject_network(route: Route) -> None:
                    await route.abort("blockedbyclient")

                await context.route("**/*", reject_network)
                page = await context.new_page()
            except Exception as exc:
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                self._lifecycle.close_session(session_id)
                if self._auto_shutdown_when_idle and not self._pages:
                    await self._shutdown_browser()
                raise BrowserError("BROWSER_START_BLOCKED") from exc
            first_tab = _PrivateTab(tab_id="tab-1", page=page)
            self._pages[session_id] = _PrivatePage(
                context=context,
                page=page,
                tabs={"tab-1": first_tab},
                active_tab_id="tab-1",
                next_tab_seq=2,
            )
            self._session_scopes[session_id] = (tenant_id, user_id, task_id)

    def _tab(self, session_id: str, tab_id: str | None = None) -> _PrivateTab:
        obj = self._pages.get(session_id)
        if obj is None or self._browser is None or not self._browser.is_connected():
            raise BrowserError("BROWSER_CRASHED")
        target_id = tab_id or obj.active_tab_id
        tab = obj.tabs.get(target_id)
        if tab is None:
            raise BrowserError("TAB_NOT_FOUND")
        if tab.page.is_closed():
            raise BrowserError("BROWSER_CRASHED")
        self._lifecycle.touch(session_id)
        return tab

    def _page(self, session_id: str) -> Page:
        return self._tab(session_id).page

    def _classify_error(
        self,
        session_id: str,
        exc: Exception,
        *,
        timeout_code: str = "BROWSER_TIMEOUT",
        default_code: str = "BROWSER_CRASHED",
    ) -> BrowserError:
        obj = self._pages.get(session_id)
        if obj is None or obj.page.is_closed() or self._browser is None or not self._browser.is_connected():
            return BrowserError("BROWSER_CRASHED")
        if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
            return BrowserError(timeout_code)
        return BrowserError(default_code)

    @staticmethod
    def _locator(page: Page, target: BrowserTarget) -> Locator:
        if target.kind == "role":
            role_arg: Any = target.selector
            if target.role_name is not None:
                return page.get_by_role(role_arg, name=target.role_name, exact=True)
            return page.get_by_role(role_arg)
        if target.kind == "label":
            return page.get_by_label(target.selector, exact=True)
        if target.kind == "test_id":
            return page.get_by_test_id(target.selector)
        return page.locator(target.selector)

    async def _strict_target(self, page: Page, target: BrowserTarget) -> Locator:
        loc = self._locator(page, target)
        count = await loc.count()
        if count == 0:
            raise BrowserError("TARGET_NOT_FOUND")
        if count > 1:
            raise BrowserError("TARGET_AMBIGUOUS")
        if not await loc.is_visible() or not await loc.is_enabled():
            raise BrowserError("TARGET_NOT_INTERACTABLE")
        return loc

    @staticmethod
    async def _detect_challenge(page: Page) -> str | None:
        if await page.locator("[data-auth-wall='true'], input[type='password']").count() > 0:
            return "NEEDS_LOGIN"
        if (
            await page.locator(
                "[data-captcha='true'], iframe[src*='recaptcha'], iframe[src*='hcaptcha'], "
                "iframe[src*='turnstile'], .g-recaptcha, .cf-turnstile"
            ).count()
            > 0
        ):
            return "CAPTCHA_CHALLENGE"
        return None

    async def render(
        self,
        session_id: str,
        html: str,
        *,
        origin_url: str | None = None,
        status: int = 200,
    ) -> str:
        async with self._lock:
            try:
                tab = self._tab(session_id)
                page = tab.page
                if origin_url is not None:
                    obj = self._pages[session_id]

                    async def fulfill_main_only(route: Route) -> None:
                        if route.request.url == origin_url and route.request.resource_type == "document":
                            await route.fulfill(status=status, body=html, content_type="text/html; charset=utf-8")
                        else:
                            await route.abort("blockedbyclient")

                    await obj.context.unroute("**/*")
                    await obj.context.route("**/*", fulfill_main_only)
                    try:
                        await page.goto(origin_url, wait_until="domcontentloaded", timeout=10_000)
                    finally:

                        async def reject_network(route: Route) -> None:
                            await route.abort("blockedbyclient")

                        await obj.context.unroute("**/*")
                        await obj.context.route("**/*", reject_network)
                    tab.logical_url = origin_url
                else:
                    await page.set_content(html, wait_until="domcontentloaded", timeout=10_000)
                    tab.logical_url = None
                tab.page_generation += 1
                if status in (401, 403):
                    return "NEEDS_LOGIN"
                challenge = await self._detect_challenge(page)
                return challenge or "OK"
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(session_id, exc) from exc

    async def set_tab_url(self, session_id: str, url: str | None, *, tab_id: str | None = None) -> None:
        async with self._lock:
            tab = self._tab(session_id, tab_id)
            tab.logical_url = url
            tab.page_generation += 1

    async def open_tab(
        self,
        session_id: str,
        *,
        html: str | None = None,
        origin_url: str | None = None,
        max_tabs: int = 6,
    ) -> TabSummary:
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None or self._browser is None or not self._browser.is_connected():
                raise BrowserError("BROWSER_CRASHED")
            if len(obj.tabs) >= max_tabs:
                raise BrowserError("TAB_QUOTA")
            tab_id = f"tab-{obj.next_tab_seq}"
            obj.next_tab_seq += 1
            page = await obj.context.new_page()
            tab = _PrivateTab(tab_id=tab_id, page=page, logical_url=origin_url)
            obj.tabs[tab_id] = tab
            if html is not None:
                await page.set_content(html, wait_until="domcontentloaded", timeout=10_000)
            title = ""
            try:
                title = str(await page.title())[:120]
            except Exception:
                title = ""
            effective_url = tab.logical_url or (str(page.url) if page.url != "about:blank" else None)
            return TabSummary(
                tab_id=tab.tab_id,
                title=title,
                safe_origin=safe_origin_of(effective_url),
                active=(obj.active_tab_id == tab.tab_id),
                page_generation=tab.page_generation,
            )

    async def list_tabs(self, session_id: str) -> list[TabSummary]:
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None or self._browser is None or not self._browser.is_connected():
                raise BrowserError("BROWSER_CRASHED")
            out: list[TabSummary] = []
            for tid, tab in obj.tabs.items():
                if tab.page.is_closed():
                    continue
                title = ""
                try:
                    title = str(await tab.page.title())[:120]
                except Exception:
                    title = ""
                raw_url = str(tab.page.url) if tab.page.url else ""
                effective_url = tab.logical_url if raw_url in ("", "about:blank") else raw_url
                out.append(
                    TabSummary(
                        tab_id=tid,
                        title=title,
                        safe_origin=safe_origin_of(effective_url),
                        active=(obj.active_tab_id == tid),
                        page_generation=tab.page_generation,
                    )
                )
            return out

    async def select_tab(self, session_id: str, tab_id: str) -> TabSummary:
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None or self._browser is None or not self._browser.is_connected():
                raise BrowserError("BROWSER_CRASHED")
            tab = obj.tabs.get(tab_id)
            if tab is None:
                raise BrowserError("TAB_NOT_FOUND")
            if tab.page.is_closed():
                raise BrowserError("BROWSER_CRASHED")
            obj.active_tab_id = tab_id
            obj.page = tab.page
            tab.page_generation += 1
            title = ""
            try:
                title = str(await tab.page.title())[:120]
            except Exception:
                title = ""
            raw_url = str(tab.page.url) if tab.page.url else ""
            effective_url = tab.logical_url if raw_url in ("", "about:blank") else raw_url
            return TabSummary(
                tab_id=tab_id,
                title=title,
                safe_origin=safe_origin_of(effective_url),
                active=True,
                page_generation=tab.page_generation,
            )

    async def close_tab(self, session_id: str, tab_id: str) -> None:
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None:
                raise BrowserError("BROWSER_CRASHED")
            if len(obj.tabs) <= 1 or tab_id not in obj.tabs:
                raise BrowserError("TAB_NOT_CLOSABLE")
            tab = obj.tabs.pop(tab_id)
            try:
                await tab.page.close()
            except Exception:
                pass
            if obj.active_tab_id == tab_id:
                next_id, next_tab = next(iter(obj.tabs.items()))
                obj.active_tab_id = next_id
                obj.page = next_tab.page

    async def scroll(self, session_id: str, *, delta_y: int = 400, tab_id: str | None = None) -> None:
        async with self._lock:
            try:
                tab = self._tab(session_id, tab_id)
                await tab.page.evaluate("(dy) => window.scrollBy(0, dy)", int(delta_y))
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(session_id, exc) from exc

    async def inspect_privacy(self, session_id: str, tab_id: str | None = None) -> PrivacyInspection:
        import hashlib
        import json

        async with self._lock:
            tab = self._tab(session_id, tab_id)
            page = tab.page
            raw_url = str(page.url) if page.url else ""
            effective_url = tab.logical_url if raw_url in ("", "about:blank") else raw_url
            main_origin = safe_origin_of(effective_url)
            frames = list(page.frames)
            frame_origins: list[str] = []
            for frame in frames:
                if frame is page.main_frame:
                    continue
                f_url = str(frame.url or "")
                if f_url and f_url not in ("about:blank", "about:srcdoc"):
                    f_origin = safe_origin_of(f_url)
                    if f_origin is None or main_origin is None or f_origin != main_origin:
                        return PrivacyInspection(
                            allowed=False,
                            reason="CROSS_ORIGIN_IFRAME",
                            tab_id=tab.tab_id,
                            page_generation=tab.page_generation,
                            frame_count=len(frames),
                            dom_signature="blocked:cross-origin-iframe",
                            safe_origin=main_origin,
                            url=effective_url,
                        )
                    frame_origins.append(f_origin)

            dom_summaries: list[dict[str, Any]] = []
            for frame in frames:
                try:
                    res = await asyncio.wait_for(frame.evaluate(_PRIVACY_DOM_INSPECT_JS), timeout=1.5)
                except Exception:
                    return PrivacyInspection(
                        allowed=False,
                        reason="INDETERMINATE",
                        tab_id=tab.tab_id,
                        page_generation=tab.page_generation,
                        frame_count=len(frames),
                        dom_signature="blocked:indeterminate",
                        safe_origin=main_origin,
                        url=effective_url,
                    )
                if not isinstance(res, dict):
                    return PrivacyInspection(
                        allowed=False,
                        reason="INDETERMINATE",
                        tab_id=tab.tab_id,
                        page_generation=tab.page_generation,
                        frame_count=len(frames),
                        dom_signature="blocked:invalid-inspect",
                        safe_origin=main_origin,
                        url=effective_url,
                    )
                reason = res.get("reason")
                if isinstance(reason, str) and reason:
                    return PrivacyInspection(
                        allowed=False,
                        reason=reason,
                        tab_id=tab.tab_id,
                        page_generation=tab.page_generation,
                        frame_count=len(frames),
                        dom_signature=f"blocked:{reason}",
                        safe_origin=main_origin,
                        url=effective_url,
                    )
                dom_summaries.append(res)

            sig_payload = json.dumps(
                {
                    "url": effective_url,
                    "tab": tab.tab_id,
                    "gen": tab.page_generation,
                    "frames": frame_origins,
                    "dom": dom_summaries,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            return PrivacyInspection(
                allowed=True,
                reason=None,
                tab_id=tab.tab_id,
                page_generation=tab.page_generation,
                frame_count=len(frames),
                dom_signature=hashlib.sha256(sig_payload).hexdigest(),
                safe_origin=main_origin,
                url=effective_url,
            )

    async def capture_frame(
        self,
        session_id: str,
        *,
        tab_id: str | None = None,
        image_format: Literal["jpeg", "webp"] = "jpeg",
        quality: int = 70,
        max_width: int = 1280,
        max_height: int = 720,
        max_bytes: int = 512 * 1024,
        skip_if_busy: bool = True,
    ) -> RawCaptureResult | None:
        if skip_if_busy and self._lock.locked():
            return None
        async with self._lock:
            try:
                tab = self._tab(session_id, tab_id)
                page = tab.page
                vp = page.viewport_size or {"width": max_width, "height": max_height}
                cur_w = int(vp.get("width") or max_width)
                cur_h = int(vp.get("height") or max_height)
                if cur_w > max_width or cur_h > max_height:
                    cur_w = min(cur_w, max_width)
                    cur_h = min(cur_h, max_height)
                    await page.set_viewport_size({"width": cur_w, "height": cur_h})
                # Playwright screenshot natively supports jpeg/png; capture bounded JPEG frame.
                del image_format
                raw_bytes = bytes(
                    await page.screenshot(
                        type="jpeg",
                        quality=quality,
                        full_page=False,
                        timeout=3000,
                    )
                )
                if len(raw_bytes) > max_bytes:
                    raise BrowserError("FRAME_TOO_LARGE")
                return RawCaptureResult(
                    data=raw_bytes,
                    width=cur_w,
                    height=cur_h,
                    mime_type="image/jpeg",
                    tab_id=tab.tab_id,
                    page_generation=tab.page_generation,
                )
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(session_id, exc) from exc

    async def export_storage_state(self, session_id: str) -> dict[str, Any]:
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None or obj.page.is_closed():
                raise BrowserError("BROWSER_CRASHED")
            state = await obj.context.storage_state()
            return dict(state)

    async def cookies_for_url(self, session_id: str, url: str) -> str:
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None or obj.page.is_closed():
                raise BrowserError("BROWSER_CRASHED")
            cookies = await obj.context.cookies([url])
            return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))

    async def apply_set_cookies(self, session_id: str, origin_url: str, set_cookies: tuple[str, ...]) -> None:
        if not set_cookies:
            return
        async with self._lock:
            obj = self._pages.get(session_id)
            if obj is None or obj.page.is_closed():
                raise BrowserError("BROWSER_CRASHED")
            u = urlsplit(origin_url)
            host = (u.hostname or "").lower()
            is_https = u.scheme.lower() == "https"
            to_add: list[dict[str, Any]] = []
            for raw_hdr in set_cookies:
                jar = SimpleCookie()
                try:
                    jar.load(raw_hdr)
                except CookieError:
                    jar.clear()
                for name, morsel in jar.items():
                    if not name:
                        continue
                    secure = bool(morsel["secure"])
                    if secure and not is_https:
                        continue
                    domain_attr = str(morsel["domain"] or "").strip().lstrip(".").lower()
                    if domain_attr and not (host == domain_attr or host.endswith("." + domain_attr)):
                        continue
                    path_attr = str(morsel["path"] or "").strip() or "/"
                    cookie: dict[str, Any] = {
                        "name": name,
                        "value": morsel.value,
                        "httpOnly": bool(morsel["httponly"]),
                        "secure": secure,
                    }
                    if domain_attr:
                        cookie["domain"] = domain_attr
                        cookie["path"] = path_attr
                    else:
                        cookie["url"] = f"{u.scheme.lower()}://{u.netloc}{path_attr}"
                    max_age = str(morsel["max-age"] or "").strip()
                    expires_raw = str(morsel["expires"] or "").strip()
                    if max_age.isdigit():
                        cookie["expires"] = datetime.now(UTC).timestamp() + int(max_age)
                    elif expires_raw:
                        try:
                            cookie["expires"] = parsedate_to_datetime(expires_raw).timestamp()
                        except Exception:
                            pass
                    to_add.append(cookie)
            if to_add:
                await obj.context.add_cookies(to_add)  # type: ignore[arg-type]

    async def restore_storage_state(
        self,
        session_id: str,
        storage_state: dict[str, Any],
        *,
        allow_js: bool = False,
    ) -> None:
        async with self._lock:
            tenant_id, user_id, task_id = self._session_scopes.get(session_id, ("default", "default", "default"))
            await self._close_locked(session_id, shutdown_if_idle=False)
        await self.start(
            session_id,
            storage_state=storage_state,
            allow_js=allow_js,
            tenant_id=tenant_id,
            user_id=user_id,
            task_id=task_id,
        )

    async def observe(self, session_id: str) -> str:
        async with self._lock:
            try:
                return await self._page(session_id).locator("body").inner_text(timeout=10_000)
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(session_id, exc) from exc

    async def click(self, session_id: str, target: BrowserTarget, *, timeout_ms: int = 5000) -> str:
        async with self._lock:
            try:
                page = self._page(session_id)
                loc = await self._strict_target(page, target)
                await loc.click(timeout=timeout_ms)
                challenge = await self._detect_challenge(page)
                return challenge or "OK"
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(
                    session_id, exc, timeout_code="ACTION_TIMEOUT", default_code="ACTION_FAILED"
                ) from exc

    async def extract_click_navigation(
        self,
        session_id: str,
        target: BrowserTarget,
        *,
        current_url: str,
        timeout_ms: int = 5000,
    ) -> dict[str, Any]:
        async with self._lock:
            try:
                page = self._page(session_id)
                loc = await self._strict_target(page, target)
                info = await loc.evaluate(
                    """el => {
                        const anchor = el.closest('a[href]');
                        if (!anchor) return { navUrl: null };
                        const raw = (anchor.getAttribute('href') || '').trim();
                        if (!raw || raw.startsWith('#')) return { navUrl: null };
                        return { navUrl: raw };
                    }""",
                    timeout=timeout_ms,
                )
                raw = info.get("navUrl") if isinstance(info, dict) else None
                if not isinstance(raw, str) or not raw:
                    return {"navUrl": None}
                return {"navUrl": urljoin(current_url, raw)}
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(
                    session_id, exc, timeout_code="ACTION_TIMEOUT", default_code="ACTION_FAILED"
                ) from exc

    async def extract_form_submission(
        self,
        session_id: str,
        target: BrowserTarget,
        inputs: tuple[FormInput, ...] = (),
        *,
        current_url: str,
        timeout_ms: int = 5000,
        apply_inputs: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            handles: list[Any] = []
            try:
                page = self._page(session_id)
                if apply_inputs:
                    for item in inputs:
                        field_loc = await self._strict_target(page, item.target)
                        await field_loc.fill(item.value, timeout=timeout_ms)
                    submit_loc = await self._strict_target(page, target)
                    info = await submit_loc.evaluate(
                        """el => {
                            const form = el.form || el.closest('form');
                            if (!form) return { hasForm: false };
                            const fields = [];
                            for (const ctrl of Array.from(form.elements)) {
                                if (!ctrl.name || ctrl.disabled) continue;
                                const typ = (ctrl.type || '').toLowerCase();
                                if ((typ === 'checkbox' || typ === 'radio') && !ctrl.checked) continue;
                                if (typ === 'submit' || typ === 'button') {
                                    if (ctrl !== el) continue;
                                }
                                fields.push([String(ctrl.name), String(ctrl.value ?? '')]);
                            }
                            return {
                                hasForm: true,
                                action: String(form.getAttribute('action') || ''),
                                method: String(form.getAttribute('method') || 'GET').toUpperCase(),
                                fields: fields,
                            };
                        }""",
                        timeout=timeout_ms,
                    )
                else:
                    # Non-mutating DOM preview: resolve elements strictly without writing .fill() values.
                    override_pairs: list[tuple[Any, str]] = []
                    for item in inputs:
                        field_loc = await self._strict_target(page, item.target)
                        fh = await field_loc.element_handle(timeout=timeout_ms)
                        if fh is None:
                            raise BrowserError("ACTION_FAILED")
                        handles.append(fh)
                        override_pairs.append((fh, item.value))
                    submit_loc = await self._strict_target(page, target)
                    submit_handle = await submit_loc.element_handle(timeout=timeout_ms)
                    if submit_handle is None:
                        raise BrowserError("ACTION_FAILED")
                    handles.append(submit_handle)
                    info = await asyncio.wait_for(
                        page.evaluate(
                            """([submitEl, overrides]) => {
                                const form = submitEl.form || submitEl.closest('form');
                                if (!form) return { hasForm: false };
                                const ov = new Map();
                                for (const pair of overrides) {
                                    ov.set(pair[0], String(pair[1] ?? ''));
                                }
                                const fields = [];
                                for (const ctrl of Array.from(form.elements)) {
                                    if (!ctrl.name || ctrl.disabled) continue;
                                    const typ = (ctrl.type || '').toLowerCase();
                                    if ((typ === 'checkbox' || typ === 'radio') && !ctrl.checked) continue;
                                    if (typ === 'submit' || typ === 'button') {
                                        if (ctrl !== submitEl) continue;
                                    }
                                    const val = ov.has(ctrl) ? ov.get(ctrl) : String(ctrl.value ?? '');
                                    fields.push([String(ctrl.name), val]);
                                }
                                return {
                                    hasForm: true,
                                    action: String(form.getAttribute('action') || ''),
                                    method: String(form.getAttribute('method') || 'GET').toUpperCase(),
                                    fields: fields,
                                };
                            }""",
                            [submit_handle, [[fh, val] for fh, val in override_pairs]],
                        ),
                        timeout=timeout_ms / 1000.0,
                    )
                if not isinstance(info, dict) or not info.get("hasForm"):
                    return {"hasForm": False}
                raw_action = str(info.get("action") or "").strip()
                action_url = urljoin(current_url, raw_action) if raw_action else current_url
                method = str(info.get("method") or "GET").upper()
                if method not in ("GET", "POST"):
                    method = "GET"
                pairs = [
                    (str(pair[0]), str(pair[1]))
                    for pair in (info.get("fields") or [])
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                ]
                return {"hasForm": True, "action": action_url, "method": method, "fields": pairs}
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(
                    session_id, exc, timeout_code="ACTION_TIMEOUT", default_code="ACTION_FAILED"
                ) from exc
            finally:
                for fh in handles:
                    try:
                        await fh.dispose()
                    except Exception:
                        pass

    async def submit(
        self,
        session_id: str,
        target: BrowserTarget,
        inputs: tuple[FormInput, ...] = (),
        *,
        timeout_ms: int = 5000,
    ) -> str:
        async with self._lock:
            try:
                page = self._page(session_id)
                for item in inputs:
                    field_loc = await self._strict_target(page, item.target)
                    await field_loc.fill(item.value, timeout=timeout_ms)
                submit_loc = await self._strict_target(page, target)
                await submit_loc.click(timeout=timeout_ms)
                challenge = await self._detect_challenge(page)
                return challenge or "OK"
            except BrowserError:
                raise
            except Exception as exc:
                raise self._classify_error(
                    session_id, exc, timeout_code="ACTION_TIMEOUT", default_code="ACTION_FAILED"
                ) from exc

    def set_human_takeover(self, session_id: str, active: bool, *, now: float | None = None) -> None:
        """Protect or unprotect a session from idle reaping during Human Takeover."""
        self._lifecycle.set_human_takeover(session_id, active, now=now)

    def set_live_observe(self, session_id: str, active: bool, *, now: float | None = None) -> None:
        """Protect or unprotect a session from idle reaping during Live Observation."""
        self._lifecycle.set_live_observe(session_id, active, now=now)

    def lifecycle_status(self) -> dict[str, Any]:
        """Expose on-demand browser lifecycle metrics alongside live Chromium process status."""
        snap = self._lifecycle.status()
        snap["browserProcessRunning"] = self._browser is not None and self._browser.is_connected()
        return snap

    async def reap_idle_sessions(self, *, now: float | None = None) -> list[str]:
        """Reap idle sessions past AIAGENT_BROWSER_IDLE_TIMEOUT_S and shut down Chromium when idle."""
        async with self._lock:
            reaped = self._lifecycle.reap_idle(now=now)
            for session_id in reaped:
                self._session_scopes.pop(session_id, None)
                obj = self._pages.pop(session_id, None)
                if obj is not None:
                    try:
                        await obj.context.close()
                    except Exception:
                        pass
            if self._auto_shutdown_when_idle and not self._pages:
                await self._shutdown_browser()
            return reaped

    def start_idle_reaper(self, *, interval_s: float = 15.0) -> None:
        """Start a background task that periodically reaps idle browser sessions."""
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        poll = max(1.0, float(interval_s))

        async def _loop() -> None:
            while True:
                await asyncio.sleep(poll)
                await self.reap_idle_sessions()

        self._reaper_task = asyncio.create_task(_loop())

    async def stop_idle_reaper(self) -> None:
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _close_locked(self, session_id: str, *, shutdown_if_idle: bool = True) -> None:
        self._session_scopes.pop(session_id, None)
        obj = self._pages.pop(session_id, None)
        if obj is not None:
            try:
                await obj.context.close()
            except Exception:
                pass  # crash cleanup: no secrets or raw exception to caller
        self._lifecycle.close_session(session_id)
        if shutdown_if_idle and self._auto_shutdown_when_idle and not self._pages:
            await self._shutdown_browser()

    async def close(self, session_id: str) -> None:
        async with self._lock:
            await self._close_locked(session_id)

    async def _shutdown_browser(self) -> None:
        browser, pw = self._browser, self._playwright
        self._browser, self._playwright = None, None
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass

    async def shutdown_if_idle(self) -> bool:
        """Close the underlying browser process when zero sessions remain open."""
        async with self._lock:
            if self._pages:
                return False
            await self._shutdown_browser()
            return True

    async def shutdown(self) -> None:
        await self.stop_idle_reaper()
        async with self._lock:
            for session_id in tuple(self._pages):
                await self._close_locked(session_id, shutdown_if_idle=False)
            self._lifecycle.close_all()
            await self._shutdown_browser()
