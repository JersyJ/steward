import asyncio
import contextlib
import logging
import math
import re
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from pydantic import BaseModel, Field, ValidationError, model_validator
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from steward.inbox.accounts import (
    SLUG_PATTERN,
    Accounts,
    ReloadingAccounts,
    Slug,
    StewardAccount,
    UserAccount,
)
from steward.inbox.models import (
    CLIENT_FRAME,
    MARKDOWN_KINDS,
    SNOOZE_SPANS,
    TEXT_KINDS,
    TEXT_LIMIT,
    AckFrame,
    Action,
    HelloFrame,
    ItemId,
    ItemIn,
    ItemsSyncFrame,
    ItemUpsertFrame,
    NoticesSyncFrame,
    Press,
    PressDispatchFrame,
    PressResultFrame,
    PushOff,
    PushSubscription,
)
from steward.inbox.passwords import verify_password
from steward.inbox.push import (
    PushMessage,
    PushSender,
    VapidSender,
    arrival_message,
    offline_message,
    send_all,
)
from steward.inbox.settings import InboxSettings
from steward.inbox.store import NOTE_LIMIT, Refused, StewardStatus, Store
from steward.inbox.views import Group, ItemView, KeptLine, line_look

HERE = Path(__file__).parent
SESSION_COOKIE = "__Host-steward"
"""The __Host- prefix makes the browser refuse the cookie unless it is Secure, for /, and without Domain."""

SECONDS_PER_DAY = 86_400
SECONDS_PER_MINUTE = 60

MAX_BODY_BYTES = 2 * 1024 * 1024
"""Largest request body or WebSocket frame accepted."""

FAILED_LOGIN_DELAY = 2.0
"""Seconds a failed login holds the login lock, so guesses go one at a time and slowly."""

DUMMY_PASSWORD_HASH = "scrypt$32768$8$1$AAAAAAAAAAAAAAAAAAAAAA==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
"""Valid scrypt hash evaluated when an unknown username is submitted, preventing username timing leaks."""

WS_HELLO_TIMEOUT = 30.0
"""Seconds a newly opened WebSocket has to send its initial `hello` frame."""

OFFLINE_TICK_SECONDS = 60.0
"""How often the server checks for expired presses and stewards that have stayed offline past threshold."""

CHECK_LATE_AFTER = timedelta(minutes=15)
"""How old Steward Watch's last check may be in working hours before the header warns."""

WORKDAY_START = clock_time(8)
WORKDAY_END = clock_time(18)
SATURDAY = 5
"""Working hours on the steward's clock, Monday to Friday."""

BUSY_REFRESH = 3
QUIET_REFRESH = 15
"""Seconds between htmx list refreshes while a press is queued/running vs. idle."""

RELOAD_EVENT = "reload"
"""Event inbox.js dispatches when the list shows a newer version of the open item."""

NOTICE_TOKEN = re.compile(rf"^(?P<slug>{SLUG_PATTERN[1:-1]})/(?P<id>[0-9a-f]{{16}})$")
"""Form token identifying one notice on one steward: `<steward_slug>/<16-hex>`."""


@dataclass(frozen=True)
class GroupLook:
    """How the list shows one group: its heading, and the line it shows when empty."""

    group: Group
    label: str
    empty: str


GROUPS = (
    GroupLook(Group.NEEDS, "Needs you", "Nothing needs you."),
    GroupLook(Group.RUNNING, "Running", "Nothing running."),
    GroupLook(Group.DONE, "Done", "Nothing done yet."),
)


@dataclass(frozen=True)
class ListGroup:
    """One group of the list with the items in it."""

    group: Group
    label: str
    empty: str
    views: list[ItemView]


@dataclass(frozen=True)
class StewardPill:
    """One steward's header status pill."""

    slug: str
    label: str
    state: str
    text: str
    check: CheckStatus | None
    offline_minutes: int | None
    never_connected: bool


@dataclass(frozen=True)
class CheckStatus:
    """Steward Watch's last finished check in the header."""

    text: str
    late: bool


def check_status(checked: datetime | None, now: float) -> CheckStatus | None:
    """Steward Watch's last check as the header shows it, on the steward's clock; None when none was sent."""
    if checked is None:
        return None
    local = datetime.fromtimestamp(now, checked.tzinfo)
    start = datetime.combine(local.date(), WORKDAY_START, checked.tzinfo)
    end = datetime.combine(local.date(), WORKDAY_END, checked.tzinfo)
    working = local.weekday() < SATURDAY and start <= local < end
    late = working and local - max(checked, start) > CHECK_LATE_AFTER
    shown = checked.strftime("%H:%M" if checked.date() == local.date() else "%a %H:%M")
    return CheckStatus(f"Checked {shown}", late)


def _in_working_hours(last_check: datetime | None, now: float) -> bool:
    """True when offline pushes should fire: always if no timezone is known yet, else Mon-Fri 08-18."""
    if last_check is None or last_check.tzinfo is None:
        return True
    local = datetime.fromtimestamp(now, last_check.tzinfo)
    start = datetime.combine(local.date(), WORKDAY_START, last_check.tzinfo)
    end = datetime.combine(local.date(), WORKDAY_END, last_check.tzinfo)
    return local.weekday() < SATURDAY and start <= local < end


def _steward_pill(status: StewardStatus, now: float) -> StewardPill:
    if status.connected:
        return StewardPill(
            slug=status.slug,
            label=status.label,
            state="online",
            text="online",
            check=check_status(status.last_check, now),
            offline_minutes=None,
            never_connected=False,
        )
    if status.last_seen is None:
        return StewardPill(
            slug=status.slug,
            label=status.label,
            state="never",
            text="not connected yet",
            check=check_status(status.last_check, now),
            offline_minutes=None,
            never_connected=True,
        )
    since = status.disconnected_at or status.last_seen
    away = max(1, math.ceil(max(0.0, now - since) / SECONDS_PER_MINUTE))
    return StewardPill(
        slug=status.slug,
        label=status.label,
        state="offline",
        text=f"offline {away} min",
        check=check_status(status.last_check, now),
        offline_minutes=away,
        never_connected=False,
    )


@dataclass(frozen=True)
class Preset:
    """A quick note of the instruction bar: its button label and the sentence it fills in."""

    label: str
    text: str


FENCE = "```"
LIST_ITEM = re.compile(r"^\s*(?:(?P<bullet>[-*])|(?P<number>\d{1,9})\.)\s+(?P<text>.*)$")
INLINE = re.compile(
    r"`(?P<code>[^`]+)`"
    r"|\[(?P<label>[^\[\]]+)\]\((?P<target>https?://(?:[^\s()&]|&amp;)+)\)"
    r"|(?P<url>https?://(?:[^\s&]|&amp;)+)"
    r"|\*\*(?P<bold>[^*\s](?:[^*]*?[^*\s])?)\*\*"
    r"|(?<![\w*])\*(?P<italic>[^*\s](?:[^*]*?[^*\s])?)\*(?![\w*])"
)

PRESETS = (
    Preset("Ask for details", "Ask them for the details you are missing: …"),
    Preset("Approve", "Approve it and tell them it is done."),
    Preset("Draft only", "Prepare the reply as a draft only; I will send it myself."),
)

ALERT_PRESETS = (
    Preset("Look deeper", "Look deeper at …"),
    Preset("Still happening?", "Check whether it is still happening."),
    Preset("Since when?", "Find out since when it happens and how often."),
)

URL_TRAIL = ".,;:!?)"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
    "worker-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)

SERVICE_WORKER = HERE / "static" / "sw.js"

log = logging.getLogger(__name__)
templates = Jinja2Templates(directory=HERE / "templates")


@dataclass
class ActiveSteward:
    """One live WebSocket connection for a steward."""

    websocket: WebSocket
    worker_id: str
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class StewardHub:
    """Registry of active steward WebSockets with last-connection-wins replacement."""

    def __init__(self) -> None:
        """Start with no connected stewards."""
        self._active: dict[str, ActiveSteward] = {}

    async def register(self, steward_id: str, websocket: WebSocket, worker_id: str) -> ActiveSteward:
        """Attach `websocket` to `steward_id`, closing any superseded socket immediately."""
        previous = self._active.get(steward_id)
        entry = ActiveSteward(websocket=websocket, worker_id=worker_id)
        self._active[steward_id] = entry
        if previous is not None and previous.websocket is not websocket:
            with contextlib.suppress(Exception):
                await previous.websocket.close(code=4000, reason="superseded")
        return entry

    def unregister(self, steward_id: str, websocket: WebSocket) -> bool:
        """Remove `websocket` only if it is still the active socket for `steward_id`.

        Returns True when the steward is now disconnected (not already replaced by a newer socket).
        """
        current = self._active.get(steward_id)
        if current is None or current.websocket is not websocket:
            return False
        del self._active[steward_id]
        return True

    def get(self, steward_id: str) -> ActiveSteward | None:
        """Active connection for `steward_id`, or None."""
        return self._active.get(steward_id)

    async def send_frame(self, entry: ActiveSteward, payload: str) -> bool:
        """Send one JSON text frame under `entry`'s send lock; returns False on disconnect."""
        async with entry.send_lock:
            try:
                await entry.websocket.send_text(payload)
            except Exception:
                return False
            return True

    async def dispatch_presses(self, steward_id: str, presses: list[Press]) -> bool:
        """Send queued presses immediately if `steward_id` is connected."""
        entry = self._active.get(steward_id)
        if entry is None:
            return False
        for press in presses:
            frame = PressDispatchFrame(press=press).model_dump_json()
            if not await self.send_frame(entry, frame):
                return False
        return True

    async def close_all(self) -> None:
        """Close every active WebSocket on server shutdown."""
        entries = list(self._active.values())
        self._active.clear()
        for entry in entries:
            with contextlib.suppress(Exception):
                await entry.websocket.close(code=1001, reason="server shutdown")


class LoginRequired(Exception):
    """The request needs a valid sign-in."""


class PressForm(BaseModel):
    """A button press targeting one item of one steward."""

    steward: Slug
    item_id: ItemId
    action: Action
    span: str | None = None
    plan_id: str | None = None
    line: list[int] = []
    text: list[str] = []
    note: str | None = None

    @model_validator(mode="after")
    def _fits_the_action(self) -> PressForm:
        if self.span is not None and (self.action is not Action.SNOOZE or self.span not in SNOOZE_SPANS):
            raise ValueError("unknown snooze span")
        if self.action is not Action.YES and (self.plan_id is not None or self.line or self.text):
            raise ValueError("plan lines without a yes")
        if len(self.line) != len(self.text):
            raise ValueError("a line without its text")
        if self.action is not Action.INSTRUCT and self.note is not None:
            raise ValueError("a note without an instruction")
        return self

    @property
    def kept_lines(self) -> list[KeptLine]:
        """For Yes, each kept line with its text."""
        return [KeptLine(index, text) for index, text in zip(self.line, self.text, strict=True)]


class DismissForm(BaseModel):
    """Notice strip dismiss button: one or more `<steward_slug>/<16-hex>` notice tokens."""

    notice_id: list[str] = Field(min_length=1)

    @property
    def parsed(self) -> list[tuple[str, str]]:
        """Validated `(steward_slug, notice_id)` pairs; invalid tokens raise ValueError."""
        pairs: list[tuple[str, str]] = []
        for raw in self.notice_id:
            match = NOTICE_TOKEN.fullmatch(raw)
            if match is None:
                raise ValueError("invalid notice token")
            pairs.append((match["slug"], match["id"]))
        return pairs


def _store(request: Request) -> Store:
    return request.app.state.store


def _accounts(request: Request) -> Accounts | ReloadingAccounts:
    return request.app.state.accounts


def _hub(request: Request) -> StewardHub:
    return request.app.state.hub


def _settings(request: Request) -> InboxSettings:
    return request.app.state.settings


def _clock(request: Request) -> Callable[[], float]:
    return request.app.state.clock


def _push_on(request: Request) -> None:
    if request.app.state.sender is None:
        raise HTTPException(status_code=404, detail="Notifications are off on this inbox.")


def _current_user(
    request: Request,
    store: Annotated[Store, Depends(_store)],
    accounts: Annotated[Accounts | ReloadingAccounts, Depends(_accounts)],
) -> UserAccount:
    """Authenticate the signed-in browser session and return its owning `UserAccount`."""
    user_id = request.session.get("user")
    generation = request.session.get("generation")
    if not isinstance(user_id, str) or not isinstance(generation, str):
        raise LoginRequired
    user = accounts.user(user_id)
    if user is None or generation != store.session_generation(user.id):
        raise LoginRequired
    return user


def _same_origin(request: Request, settings: Annotated[InboxSettings, Depends(_settings)]) -> None:
    if request.headers.get("origin") != settings.origin:
        raise HTTPException(status_code=403, detail="This request did not come from the inbox page.")


StoreDep = Annotated[Store, Depends(_store)]
AccountsDep = Annotated[Accounts | ReloadingAccounts, Depends(_accounts)]
HubDep = Annotated[StewardHub, Depends(_hub)]
SettingsDep = Annotated[InboxSettings, Depends(_settings)]
ClockDep = Annotated[Callable[[], float], Depends(_clock)]
UserDep = Annotated[UserAccount, Depends(_current_user)]
SameOrigin = Depends(_same_origin)
PushOn = Depends(_push_on)


def _htmx(request: Request) -> bool:
    return bool(request.headers.get("hx-request"))


def _active_filter(user: UserAccount, raw: str) -> str:
    """Return `raw` when it matches one of `user`'s steward slugs, else '' (All)."""
    if raw and any(steward.slug == raw for steward in user.stewards):
        return raw
    return ""


def _list_context(
    user: UserAccount,
    views: list[ItemView],
    store: Store,
    settings: InboxSettings,
    now: float,
    steward_filter: str = "",
) -> dict:
    """Build template context for the list, notices, and per-steward header pills."""
    statuses = store.steward_statuses(user.id)
    pills = [_steward_pill(status, now) for status in statuses]
    active_pills = [p for p in pills if not steward_filter or p.slug == steward_filter]
    never_all = bool(active_pills) and all(p.never_connected for p in active_pills)
    offline_pills = [p for p in active_pills if p.offline_minutes is not None]
    multi_steward = len(user.stewards) > 1
    return {
        "user": user,
        "multi_steward": multi_steward,
        "steward_filter": steward_filter,
        "pills": pills,
        "refresh": BUSY_REFRESH if any(view.waiting for view in views) else QUIET_REFRESH,
        "groups": [
            ListGroup(
                look.group, look.label, look.empty, [view for view in views if view.group is look.group]
            )
            for look in GROUPS
        ],
        "never_synced": never_all,
        "offline_pills": offline_pills,
        "press_minutes": settings.press_lifetime // SECONDS_PER_MINUTE,
        "notices": store.notices(user.id, steward_filter or None),
    }


def markdown(text: str) -> Markup:
    """A safe Markdown subset as HTML: everything is escaped before inline formatting."""
    html: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []
    tag = "ul"
    start = 1
    code: list[str] | None = None

    def flush() -> None:
        if paragraph:
            html.append("<p>" + "<br>".join(_inline(line) for line in paragraph) + "</p>")
            paragraph.clear()
        if items:
            opening = f'<ol start="{start}">' if tag == "ol" and start != 1 else f"<{tag}>"
            html.append(opening + "".join(f"<li>{_inline(item)}</li>" for item in items) + f"</{tag}>")
            items.clear()

    for line in str(escape(text.replace("\0", ""))).splitlines():
        if code is not None:
            if line.strip().startswith(FENCE):
                html.append("<pre><code>" + "\n".join(code) + "</code></pre>")
                code = None
            else:
                code.append(line)
            continue
        item = LIST_ITEM.match(line)
        if line.strip().startswith(FENCE):
            flush()
            code = []
        elif item:
            kind = "ul" if item["bullet"] else "ol"
            if paragraph or (items and kind != tag):
                flush()
            if not items:
                tag = kind
                start = int(item["number"] or 1)
            items.append(item["text"])
        elif not line.strip():
            flush()
        else:
            if items:
                flush()
            paragraph.append(line.strip())
    if code is not None:
        html.append("<pre><code>" + "\n".join(code) + "</code></pre>")
    flush()
    return Markup("".join(html))


def _inline(text: str) -> str:
    return INLINE.sub(_inline_part, text)


def _inline_part(match: re.Match[str]) -> str:
    if match["code"] is not None:
        return f"<code>{match['code']}</code>"
    if match["label"] is not None:
        return _link(match["target"], match["label"])
    if match["url"] is not None:
        url = match["url"].rstrip(URL_TRAIL)
        return _link(url, url) + match["url"][len(url) :]
    if match["bold"] is not None:
        return f"<strong>{match['bold']}</strong>"
    return f"<em>{match['italic']}</em>"


def _link(url: str, text: str) -> str:
    anchor = f'<a href="{url}" rel="noopener noreferrer" target="_blank">{text}</a>'
    return anchor if text == url else f'{anchor} <span class="addr">({url})</span>'


templates.env.filters["markdown"] = markdown


def _item_context(
    view: ItemView | None, *, missing: bool, multi_steward: bool = False, refused: str = ""
) -> dict:
    return {
        "view": view,
        "missing": missing,
        "multi_steward": multi_steward,
        "refused": refused,
        "snooze_spans": SNOOZE_SPANS,
        "busy_refresh": BUSY_REFRESH,
        "reload_event": RELOAD_EVENT,
        "line_look": line_look,
        "markdown_kinds": MARKDOWN_KINDS,
        "text_kinds": TEXT_KINDS,
        "text_limit": TEXT_LIMIT,
        "note_limit": NOTE_LIMIT,
        "presets": PRESETS,
        "alert_presets": ALERT_PRESETS,
    }


def _item_url(steward_slug: str, item_id: str) -> str:
    return f"/?steward={quote(steward_slug, safe='')}&item={quote(item_id, safe='')}"


def _push_async(app: FastAPI, store: Store, user_id: str, message: PushMessage) -> None:
    sender = app.state.sender
    if sender is None:
        return
    task = asyncio.create_task(asyncio.to_thread(send_all, store, user_id, sender, message))
    app.state.pushes.add(task)
    task.add_done_callback(app.state.pushes.discard)


def _announce(app: FastAPI, store: Store, steward: StewardAccount, arrived: list[ItemIn]) -> None:
    if not arrived or app.state.sender is None:
        return
    user = app.state.accounts.user(steward.user_id)
    label = steward.label if user is not None and len(user.stewards) > 1 else ""
    message = arrival_message(arrived, _item_url(steward.slug, arrived[0].id), steward_label=label)
    _push_async(app, store, steward.user_id, message)


async def check_offline(app: FastAPI) -> int:
    """Expire stale presses and send offline Web Push notifications for overdue disconnected stewards."""
    store: Store = app.state.store
    settings: InboxSettings = app.state.settings
    accounts: Accounts = app.state.accounts
    now = app.state.clock()
    await asyncio.to_thread(store.expire_presses, now, settings.press_lifetime, settings.run_lifetime)
    if settings.offline_push_minutes <= 0:
        return 0
    due = await asyncio.to_thread(
        store.due_offline_alerts, now, settings.offline_push_minutes * SECONDS_PER_MINUTE
    )
    sent = 0
    for status in due:
        if not _in_working_hours(status.last_check, now):
            continue
        steward = accounts.steward_by_id(status.steward_id)
        if steward is None:
            continue
        user = accounts.user(steward.user_id)
        label = steward.label if user is not None and len(user.stewards) > 1 else ""
        tz = status.last_check.tzinfo if status.last_check and status.last_check.tzinfo else UTC
        since_ts = status.disconnected_at or now
        since_text = datetime.fromtimestamp(since_ts, tz).strftime("%H:%M")
        if app.state.sender is not None:
            await asyncio.to_thread(
                send_all, store, steward.user_id, app.state.sender, offline_message(label, since_text)
            )
            sent += 1
    return sent


async def _offline_monitor(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(OFFLINE_TICK_SECONDS)
        try:
            await check_offline(app)
        except Exception:
            log.exception("offline monitor tick failed")


def create_app(
    settings: InboxSettings | None = None,
    *,
    accounts: Accounts | ReloadingAccounts | None = None,
    clock: Callable[[], float] = time.time,
    sender: PushSender | None = None,
) -> FastAPI:
    """Build the multi-owner inbox app."""
    settings = settings or InboxSettings()
    resolved_accounts: Accounts | ReloadingAccounts = (
        accounts if accounts is not None else ReloadingAccounts(settings.accounts_file)
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        store = Store(settings.state_db, settings.mirror_db, resolved_accounts)
        store.create()
        app.state.store = store
        app.state.hub = StewardHub()
        app.state.login_lock = asyncio.Lock()
        app.state.pushes = set()
        monitor = asyncio.create_task(_offline_monitor(app))
        try:
            yield
        finally:
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
            await app.state.hub.close_all()
            await asyncio.gather(*app.state.pushes, return_exceptions=True)

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, max_body_size=MAX_BODY_BYTES
    )
    app.state.settings = settings
    app.state.accounts = resolved_accounts
    app.state.clock = clock
    app.state.sender = _sender(settings, sender)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie=SESSION_COOKIE,
        max_age=settings.session_days * SECONDS_PER_DAY,
        same_site="strict",
        https_only=True,
    )
    app.add_middleware(SecurityHeaders)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.add_exception_handler(LoginRequired, _login_required)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    _routes(app)
    _ws_routes(app)
    _notice_routes(app)
    _push_routes(app)
    return app


def _sender(settings: InboxSettings, sender: PushSender | None) -> PushSender | None:
    if settings.vapid_private_key is None or settings.vapid_subject is None:
        return None
    return sender or VapidSender(settings.vapid_private_key.get_secret_value(), settings.vapid_subject)


class SecurityHeaders:
    """CSP, no sniffing, no referrer, and no caching of pages; passes WebSockets straight through."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Add security headers to HTTP responses."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        static = scope["path"].startswith("/static/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "same-origin"
                headers["Cache-Control"] = "no-cache" if static else "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def _login_required(request: Request, exc: Exception) -> Response:
    if _htmx(request):
        return Response(status_code=401, headers={"HX-Redirect": "/login"})
    if request.method == "GET":
        return RedirectResponse("/login", status_code=303)
    return _error(request, 401, "Please sign in again.")


async def _http_error(request: Request, exc: Exception) -> Response:
    status = exc.status_code if isinstance(exc, HTTPException) else 500
    detail = exc.detail if isinstance(exc, HTTPException) else "Something went wrong."
    if request.url.path.startswith("/api/"):
        return Response(status_code=status, content=str(detail), media_type="text/plain")
    return _error(request, status, str(detail))


async def _invalid_request(request: Request, exc: Exception) -> Response:
    if request.url.path.startswith("/api/"):
        return Response(status_code=400, content="Invalid request.", media_type="text/plain")
    return _error(request, 400, "This request was not valid.")


def _error(request: Request, status: int, message: str) -> HTMLResponse:
    if not _htmx(request):
        return templates.TemplateResponse(request, "error.html", {"message": message}, status_code=status)
    headers = {"HX-Retarget": "#detail", "HX-Reswap": "innerHTML"}
    return templates.TemplateResponse(
        request, "_error.html", {"message": message}, status_code=status, headers=headers
    )


async def _queue_and_dispatch(
    app: FastAPI,
    store: Store,
    hub: StewardHub,
    steward: StewardAccount,
    form: PressForm,
    settings: InboxSettings,
    now: float,
) -> str:
    """Queue a press and immediately push it over the steward's WebSocket if connected."""
    try:
        queued = await asyncio.to_thread(
            store.press,
            steward.id,
            form.item_id,
            form.action,
            now,
            form.span,
            plan_id=form.plan_id,
            lines=form.kept_lines,
            note=form.note,
        )
    except Refused as problem:
        return str(problem)
    if queued:
        active = hub.get(steward.id)
        if active is not None:
            presses = await asyncio.to_thread(
                store.claim_presses,
                steward.id,
                active.worker_id,
                now,
                settings.press_lifetime,
                settings.run_lifetime,
            )
            if presses:
                await hub.dispatch_presses(steward.id, presses)
    return ""


def _auth_routes(app: FastAPI) -> None:
    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {"failed": False, "username": ""})

    @app.post("/login", response_class=HTMLResponse, dependencies=[SameOrigin])
    async def login(
        request: Request,
        accounts: AccountsDep,
        store: StoreDep,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
    ) -> Response:
        lock = request.app.state.login_lock
        if lock.locked():
            return templates.TemplateResponse(
                request, "login.html", {"busy": True, "username": username.strip()}, status_code=429
            )
        async with lock:
            user = accounts.user(username.strip().lower())
            target_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH
            ok = await asyncio.to_thread(verify_password, password, target_hash)
            if user is None or not ok:
                log.warning("steward login failed")
                await asyncio.sleep(FAILED_LOGIN_DELAY)
                return templates.TemplateResponse(
                    request, "login.html", {"failed": True, "username": username.strip()}, status_code=401
                )
        generation = await asyncio.to_thread(store.session_generation, user.id)
        request.session.clear()
        request.session["user"] = user.id
        request.session["generation"] = generation
        return RedirectResponse("/", status_code=303)

    @app.post("/logout", dependencies=[SameOrigin])
    def logout(request: Request, user: UserDep, store: StoreDep) -> Response:
        store.end_sessions(user.id)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)


def _routes(app: FastAPI) -> None:
    _auth_routes(app)

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        user: UserDep,
        store: StoreDep,
        settings: SettingsDep,
        clock: ClockDep,
        steward: str = "",
        item: str = "",
        filter: str = "",
    ) -> HTMLResponse:
        now = clock()
        store.expire_presses(now, settings.press_lifetime, settings.run_lifetime)
        active_filter = _active_filter(user, filter)
        views = store.items(user.id, active_filter or None)
        if item and steward:
            view = next((v for v in views if v.steward_slug == steward and v.item.id == item), None)
        elif item:
            view = next((v for v in views if v.item.id == item), None)
        else:
            view = next((v for v in views if v.group is Group.NEEDS), None)
        context = (
            _list_context(user, views, store, settings, now, active_filter)
            | _item_context(view, missing=bool(item), multi_steward=len(user.stewards) > 1)
            | {
                "show": "item" if item else "list",
                "selected": view.key if view else "",
                "push_key": settings.vapid_public_key if request.app.state.sender else "",
                "multi_user": len(request.app.state.accounts.users()) > 1,
            }
        )
        return templates.TemplateResponse(request, "index.html", context)

    @app.get("/list", response_class=HTMLResponse)
    def item_list(
        request: Request,
        user: UserDep,
        store: StoreDep,
        settings: SettingsDep,
        clock: ClockDep,
        filter: str = "",
    ) -> HTMLResponse:
        now = clock()
        store.expire_presses(now, settings.press_lifetime, settings.run_lifetime)
        active_filter = _active_filter(user, filter)
        views = store.items(user.id, active_filter or None)
        context = _list_context(user, views, store, settings, now, active_filter)
        return templates.TemplateResponse(request, "_list_poll.html", context)

    @app.get("/item", response_class=HTMLResponse)
    def item_view(
        request: Request,
        user: UserDep,
        accounts: AccountsDep,
        store: StoreDep,
        settings: SettingsDep,
        clock: ClockDep,
        steward: str = "",
        item_id: Annotated[str, Query(alias="id")] = "",
    ) -> HTMLResponse:
        store.expire_presses(clock(), settings.press_lifetime, settings.run_lifetime)
        resolved = (
            accounts.steward(user.id, steward)
            if steward
            else (user.stewards[0] if len(user.stewards) == 1 else None)
        )
        view = store.item(resolved.id, item_id) if resolved is not None and item_id else None
        context = _item_context(view, missing=True, multi_steward=len(user.stewards) > 1)
        return templates.TemplateResponse(request, "_item.html", context)

    @app.post("/press", dependencies=[SameOrigin])
    async def press(
        request: Request,
        user: UserDep,
        accounts: AccountsDep,
        form: Annotated[PressForm, Form()],
        store: StoreDep,
        hub: HubDep,
        settings: SettingsDep,
        clock: ClockDep,
    ) -> Response:
        steward = accounts.steward(user.id, form.steward)
        if steward is None:
            raise HTTPException(status_code=404, detail="Unknown steward.")
        now = clock()
        refused = await _queue_and_dispatch(request.app, store, hub, steward, form, settings, now)
        if not _htmx(request):
            return RedirectResponse(_item_url(steward.slug, form.item_id), status_code=303)
        views = await asyncio.to_thread(store.items, user.id)
        view = next((v for v in views if v.steward_id == steward.id and v.item.id == form.item_id), None)
        context = _list_context(user, views, store, settings, now) | _item_context(
            view, missing=True, multi_steward=len(user.stewards) > 1, refused=refused
        )
        return templates.TemplateResponse(request, "_pressed.html", context)


async def _handle_ws_frame(
    app: FastAPI,
    store: Store,
    hub: StewardHub,
    steward: StewardAccount,
    entry: ActiveSteward,
    msg: HelloFrame | ItemsSyncFrame | ItemUpsertFrame | NoticesSyncFrame | PressResultFrame,
    settings: InboxSettings,
    now: float,
) -> None:
    if isinstance(msg, HelloFrame):
        entry.worker_id = msg.worker_id
        await _handle_hello(app, store, hub, steward, entry, msg, settings, now)
    elif isinstance(msg, ItemsSyncFrame):
        arrived = await asyncio.to_thread(
            store.items_sync,
            steward.id,
            msg.items,
            msg.notices,
            msg.checked,
            now,
            settings.press_lifetime,
            settings.run_lifetime,
        )
        _announce(app, store, steward, arrived)
        await hub.send_frame(entry, AckFrame(press_ids=[]).model_dump_json())
    elif isinstance(msg, ItemUpsertFrame):
        arrived = await asyncio.to_thread(store.item_upsert, steward.id, msg.item, now)
        _announce(app, store, steward, arrived)
        await hub.send_frame(entry, AckFrame(press_ids=[]).model_dump_json())
    elif isinstance(msg, NoticesSyncFrame):
        await asyncio.to_thread(store.notices_sync, steward.id, msg.notices, now)
        await hub.send_frame(entry, AckFrame(press_ids=[]).model_dump_json())
    elif isinstance(msg, PressResultFrame):
        pid = await asyncio.to_thread(store.apply_result, steward.id, msg.result, now)
        await hub.send_frame(entry, AckFrame(press_ids=[pid]).model_dump_json())


async def _recv_frame(
    websocket: WebSocket, *, timeout: float | None = None
) -> HelloFrame | ItemsSyncFrame | ItemUpsertFrame | NoticesSyncFrame | PressResultFrame | None:
    raw = (
        await asyncio.wait_for(websocket.receive_text(), timeout=timeout)
        if timeout is not None
        else await websocket.receive_text()
    )
    if len(raw.encode()) > MAX_BODY_BYTES:
        await websocket.close(code=1009, reason="frame too large")
        return None
    return CLIENT_FRAME.validate_json(raw)


def _ws_routes(app: FastAPI) -> None:
    @app.websocket("/api/ws")
    async def steward_ws(websocket: WebSocket) -> None:
        accounts: Accounts = websocket.app.state.accounts
        store: Store = websocket.app.state.store
        hub: StewardHub = websocket.app.state.hub
        settings: InboxSettings = websocket.app.state.settings
        clock: Callable[[], float] = websocket.app.state.clock

        scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
        steward = accounts.authenticate_steward(token) if scheme.lower() == "bearer" else None
        if steward is None:
            await websocket.close(code=1008, reason="unknown steward")
            return
        await websocket.accept()
        registered = False
        try:
            first = await _recv_frame(websocket, timeout=WS_HELLO_TIMEOUT)
            if first is None:
                return
            if not isinstance(first, HelloFrame):
                await websocket.close(code=1008, reason="expected hello")
                return
            entry = await hub.register(steward.id, websocket, first.worker_id)
            registered = True
            await _handle_hello(websocket.app, store, hub, steward, entry, first, settings, clock())
            while True:
                msg = await _recv_frame(websocket)
                if msg is None:
                    return
                await _handle_ws_frame(websocket.app, store, hub, steward, entry, msg, settings, clock())
        except TimeoutError, ValidationError:
            with contextlib.suppress(Exception):
                await websocket.close(code=1008, reason="invalid frame")
        except WebSocketDisconnect:
            pass
        finally:
            if registered and hub.unregister(steward.id, websocket):
                store.mark_disconnected(steward.id, clock())


async def _handle_hello(
    app: FastAPI,
    store: Store,
    hub: StewardHub,
    steward: StewardAccount,
    entry: ActiveSteward,
    frame: HelloFrame,
    settings: InboxSettings,
    now: float,
) -> None:
    outcome = await asyncio.to_thread(
        store.hello,
        steward.id,
        frame.worker_id,
        frame.items,
        frame.notices,
        frame.results,
        frame.holding,
        frame.checked,
        now,
        settings.press_lifetime,
        settings.run_lifetime,
    )
    await hub.send_frame(entry, AckFrame(press_ids=outcome.acked).model_dump_json())
    if outcome.presses:
        await hub.dispatch_presses(steward.id, outcome.presses)
    _announce(app, store, steward, outcome.arrived)


def _push_routes(app: FastAPI) -> None:
    @app.get("/sw.js")
    def service_worker() -> FileResponse:
        return FileResponse(SERVICE_WORKER, media_type="text/javascript")

    @app.post("/push/on", status_code=204, dependencies=[SameOrigin, PushOn])
    async def push_on(body: PushSubscription, user: UserDep, store: StoreDep, clock: ClockDep) -> Response:
        await asyncio.to_thread(store.subscribe, user.id, body, clock())
        return Response(status_code=204)

    @app.post("/push/off", status_code=204, dependencies=[SameOrigin, PushOn])
    async def push_off(body: PushOff, user: UserDep, store: StoreDep) -> Response:
        await asyncio.to_thread(store.unsubscribe, body.endpoint, user.id)
        return Response(status_code=204)


def _notice_routes(app: FastAPI) -> None:
    @app.post("/notices/dismiss", dependencies=[SameOrigin])
    async def dismiss(
        request: Request,
        user: UserDep,
        form: Annotated[DismissForm, Form()],
        store: StoreDep,
        settings: SettingsDep,
        clock: ClockDep,
    ) -> Response:
        try:
            pairs = form.parsed
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid notice id.") from exc
        await asyncio.to_thread(store.dismiss, user.id, pairs)
        if not _htmx(request):
            return RedirectResponse("/", status_code=303)
        now = clock()
        views = await asyncio.to_thread(store.items, user.id)
        context = _list_context(user, views, store, settings, now)
        return templates.TemplateResponse(request, "_list.html", context)
