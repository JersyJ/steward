import logging
from typing import Protocol

from pydantic import BaseModel
from pywebpush import Vapid, WebPushException, webpush

from steward.inbox.models import ItemIn, PushSubscription
from steward.inbox.store import Store

PUSH_TTL = 12 * 60 * 60
"""Seconds a push service keeps a message for a phone that is off or asleep."""

PUSH_TIMEOUT = 10.0
"""Seconds one push request may take."""

NO_ANSWER = 0
"""The status a sender reports when the push service did not answer."""

GONE = frozenset({404, 410})
"""Statuses with which a push service says that a subscription no longer exists."""

log = logging.getLogger(__name__)


class PushMessage(BaseModel):
    """What one notification says. Web push encrypts it for the phone, so the push service cannot read it.

    Attributes:
        title: For example "Steward: 2 new".
        body: One line per item, its number and the steward's summary or else its title, for example
            "#7 · Asks for access to the GitHub organisation".
        url: The page a tap opens, on the inbox's own origin.
    """

    title: str
    body: str
    url: str


class PushSender(Protocol):
    """Sends one message to one subscription."""

    def __call__(self, subscription: PushSubscription, payload: str) -> int:
        """Send `payload`; the push service's HTTP status, or NO_ANSWER when it did not answer."""
        ...


class VapidSender:
    """Sends web push messages signed with the inbox's VAPID key, through pywebpush."""

    def __init__(self, private_key: str, subject: str) -> None:
        """Read the private key once, so a broken key fails at start and not at the first push."""
        self.vapid = Vapid.from_string(private_key)
        self.subject = subject

    def __call__(self, subscription: PushSubscription, payload: str) -> int:
        """Send `payload`; the push service's HTTP status, or NO_ANSWER when it did not answer.

        The claims go in as a new dict each time, because pywebpush writes the push service's address
        into them.
        """
        try:
            response = webpush(
                subscription.model_dump(),
                data=payload,
                vapid_private_key=self.vapid,
                vapid_claims={"sub": self.subject},
                ttl=PUSH_TTL,
                timeout=PUSH_TIMEOUT,
            )
        except WebPushException as error:
            return error.response.status_code if error.response is not None else NO_ANSWER
        except OSError:
            return NO_ANSWER
        return response.status_code if not isinstance(response, str) else NO_ANSWER


MESSAGE_LINES = 3
"""Items a notification names one by one; the rest are counted."""

LINE_LIMIT = 90
"""Characters of one item's line in a notification."""


def arrival_line(item: ItemIn) -> str:
    """One item in a notification: its number and the steward's summary, or its title before there is one."""
    text = " ".join((item.plan.about if item.plan and item.plan.about else item.title).split())
    line = f"#{item.number} · {text}"
    return line if len(line) <= LINE_LIMIT else line[: LINE_LIMIT - 1] + "…"


def arrival_message(items: list[ItemIn], url: str, *, steward_label: str = "") -> PushMessage:
    """Notification for items entering Needs you: count + first summaries, tagged with steward when needed."""
    lines = [arrival_line(item) for item in items[:MESSAGE_LINES]]
    if len(items) > MESSAGE_LINES:
        lines.append(f"and {len(items) - MESSAGE_LINES} more")
    prefix = f"Steward ({steward_label})" if steward_label else "Steward"
    return PushMessage(title=f"{prefix}: {len(items)} new", body="\n".join(lines), url=url)


def offline_message(steward_label: str, since_text: str, url: str = "/") -> PushMessage:
    """Notification when a steward disconnects and stays offline past the configured threshold."""
    prefix = f"Steward ({steward_label})" if steward_label else "Steward"
    return PushMessage(
        title=f"{prefix}: offline",
        body=f"Disconnected since {since_text}. Check WSL or the steward service.",
        url=url,
    )


def send_all(store: Store, user_id: str, sender: PushSender, message: PushMessage) -> None:
    """Send one message to every push subscription of `user_id`, dropping gone endpoints."""
    payload = message.model_dump_json()
    for subscription in store.subscriptions(user_id):
        try:
            status = sender(subscription, payload)
        except Exception as error:
            log.warning("steward push failed: %s", type(error).__name__)
            continue
        if status in GONE:
            store.unsubscribe(subscription.endpoint)
            log.info("steward push subscription gone, dropped")
        elif status >= 300 or status == NO_ANSWER:
            log.warning("steward push failed with status %s", status)
