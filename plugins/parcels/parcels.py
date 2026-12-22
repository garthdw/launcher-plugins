#!/usr/bin/env python3
# Runs on Python 3.9, which Apple's command line tools install: `requires` can't ask for a later one.
from __future__ import annotations

import html
import json
import os
import re
import sys
import urllib.parse
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

# The reference provider runs on ordinary launcher queries, so slow imports that only lookups and saves need are made there.

PREFIX = "track "
# Parcelninja refuses urllib's default.
USER_AGENT = "parcel-tracker/1.0"
MIN_LOOKUP_CHARS = 4
# The shortest reference of a courier that's asked without being named, so half a courier's name isn't looked up.
MIN_UNNAMED_LOOKUP_CHARS = 6
LOOKUP_TIMEOUT = 8
REFRESH_TIMEOUT = 4
# Each pause in typing lists the saved shipments again, and couriers limit how often they answer.
REFRESH_AFTER = timedelta(minutes=5)
MAX_WORKERS = 8
# Relative to the plugin's data folder, which main() makes the working directory.
HISTORY_PATH = Path("history.json")


def get(url, params, timeout):
    """The answer's body, or None when the courier doesn't know the reference."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        if error.code == 429:
            raise OSError("too many lookups, try again in a few minutes") from error
        raise


def get_json(url, params, timeout):
    body = get(url, params, timeout)
    return None if body is None else json.loads(body)


def fetch(courier, reference, timeout):
    """The courier's shipments; raises OSError or ValueError when it can't say."""
    from http.client import HTTPException

    try:
        return courier.fetch(reference, timeout)
    except (AttributeError, HTTPException, KeyError, TypeError) as error:
        raise ValueError("it gave an answer that can't be read") from error


def map_concurrently(function, items):
    if not items:
        return []
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        return list(pool.map(function, items))


@dataclass(frozen=True)
class Event:
    at: str | None
    status: str | None
    location: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class Shipment:
    status: str | None
    events: list[Event]
    delivered_at: str | None = None
    due_from: str | None = None
    due_to: str | None = None
    route: str = ""
    # Who actually carries it, when the courier books others.
    carrier: str | None = None
    parcels: int | None = None
    # Tells apart shipments that share a reference, where the courier has any.
    id: int | None = None


def parse_events(raw_events, time_key):
    return [
        Event(event.get(time_key), event.get("status"), event.get("location"), event.get("message"))
        for event in raw_events or []
    ]


@dataclass(frozen=True)
class Courier:
    key: str
    name: str
    # Shape of its references: asked first for a match, and looked up unprompted, so keep it too narrow for ordinary queries.
    reference: re.Pattern | None = None
    # Another shape, which ordinary words fit too, so it only counts after the prefix.
    wordlike_reference: re.Pattern | None = None
    # Whether a lookup that names no courier asks this one.
    default: bool = False

    def query(self, reference):
        return f"{PREFIX}{self.key} {reference}"


@dataclass(frozen=True)
class Shiplogic(Courier):
    """A courier whose customer portal runs on Shiplogic."""

    # Always given: Python 3.9 needs defaults after a parent's.
    portal: str = ""
    provider_id: int = 0

    def fetch(self, reference, timeout):
        params = {"tracking_reference": reference, "provider_id": self.provider_id}
        answer = get_json(f"https://api.{self.portal}/v2/tracking/shipments", params, timeout) or {}
        return [self.shipment(raw) for raw in answer.get("shipments") or []]

    def shipment(self, raw):
        hubs = [(raw.get(key) or "").strip() for key in ("collection_hub", "delivery_hub")]
        return Shipment(
            status=raw.get("status"),
            events=parse_events(raw.get("tracking_events"), "date"),
            delivered_at=raw.get("shipment_delivered_date"),
            due_from=raw.get("shipment_estimated_delivery_from"),
            due_to=raw.get("shipment_estimated_delivery_to"),
            route=" → ".join(filter(None, hubs)),
            parcels=raw.get("parcel_count"),
            id=raw.get("shipment_id"),
        )

    def track_url(self, reference):
        return f"https://{self.portal}/track?ref={urllib.parse.quote(reference)}"


class BobGo(Courier):
    """Books parcels with other couriers under its own references."""

    def fetch(self, reference, timeout):
        answer = get_json("https://api.bobgo.co.za/v2/tracking", {"tracking_reference": reference}, timeout)
        return [self.shipment(raw) for raw in answer or []]

    def shipment(self, raw):
        return Shipment(
            status=raw.get("status"),
            events=parse_events(raw.get("checkpoints"), "time"),
            delivered_at=(raw.get("shipment_movement_events") or {}).get("delivered_time"),
            due_from=raw.get("shipment_estimated_delivery_date_from"),
            due_to=raw.get("shipment_estimated_delivery_date_to"),
            carrier=raw.get("courier_name"),
        )

    def track_url(self, _reference):
        return "https://track.bobgo.co.za/"


class Parcelninja(Courier):
    """A warehouse that ships with other couriers under its own waybills, tracked on a web page."""

    PAGE = "https://store.parcelninja.com/tracking.aspx"
    EVENT = re.compile(r"<td>([^<]+)</td>\s*<td>([^<]+)</td>")
    CARRIER = re.compile(r"Contact ([^<(]+?) \(")

    def fetch(self, reference, timeout):
        page = (get(self.PAGE, {"WaybillNo": reference}, timeout) or b"").decode("utf-8", "replace")
        events = [Event(self.south_african_time(at), html.unescape(status)) for at, status in self.EVENT.findall(page)]
        if events:
            return [self.shipment(page, events)]
        if "Waybill Number wasn't found" in page:
            return []
        raise ValueError("its tracking page had no events")

    def shipment(self, page, events):
        # Proof of delivery can be logged after the delivery itself, so the newest event isn't always the status.
        delivered = next((event for event in events if event.status.lower() == "delivered"), None)
        carrier = self.CARRIER.search(page)
        return Shipment(
            status=(delivered or events[0]).status,
            events=events,
            delivered_at=delivered and delivered.at,
            carrier=carrier and html.unescape(carrier[1]),
        )

    @staticmethod
    def south_african_time(stamp):
        return datetime.strptime(f"{stamp.strip()} +0200", "%Y-%m-%d / %I:%M:%S %p %z").isoformat()

    def track_url(self, reference):
        return f"{self.PAGE}?{urllib.parse.urlencode({'WaybillNo': reference})}"


# The Shiplogic couriers that aren't `default` share one rate limit, so they're only asked by name.
COURIERS = {
    courier.key: courier
    for courier in [
        Shiplogic(
            "tcg",
            "The Courier Guy",
            reference=re.compile(r"[A-Z]\d{12}"),
            wordlike_reference=re.compile(r"[A-Z0-9]{6}"),
            default=True,
            portal="portal.thecourierguy.co.za",
            provider_id=7,
        ),
        Shiplogic(
            "fastway",
            "Fastway",
            reference=re.compile(r"[A-Z0-9][A-Z]\d{10}"),
            default=True,
            portal="portal.fastway.co.za",
            provider_id=45,
        ),
        BobGo("bobgo", "Bob Go", reference=re.compile(r"UA[A-Z0-9]{6,8}"), default=True),
        Shiplogic("ie", "Internet Express", portal="portal.internetexpress.co.za", provider_id=9),
        Shiplogic("citi", "Citi-Sprint", portal="portal.citisprint.co.za", provider_id=39),
        Shiplogic("courierit", "CourierIT", portal="sendit.courierit.co.za", provider_id=210),
        Shiplogic("mte", "MTE Xpress", portal="portal.mtexpress.co.za", provider_id=14),
        Shiplogic("klm", "KLM Express Logistics", portal="portal.klmexpress.co.za", provider_id=19),
        Shiplogic("urgentgo", "UrgentGo Courier", portal="portal.urgentgocourier.co.za", provider_id=77),
        Parcelninja("parcelninja", "Parcelninja", reference=re.compile(r"PNJ\d{8}")),
    ]
}


def load_history():
    try:
        entries = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise ValueError("it isn't a list")
        return entries
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        # Launcher shows this. Carrying on without the entries would have the next save overwrite them.
        sys.exit(f"Can't read {HISTORY_PATH}: {error} ({HISTORY_PATH.resolve()})")


def save_history(entries):
    import tempfile

    fd, tmp_path = tempfile.mkstemp(dir=HISTORY_PATH.parent, prefix=".history.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, HISTORY_PATH)
    except OSError:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def update_history(change):
    """Saves what `change` makes of the entries, and returns it."""
    import fcntl

    # A refresh and an action on a row run at once, in processes of their own.
    with open("history.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = load_history()
        changed = change(entries)
        if changed != entries:
            save_history(changed)
        return changed


def entry_key(entry):
    return entry["courier"], entry["reference"], entry["shipment"]["id"]


def humanise(status):
    return (status or "unknown").replace("-", " ").capitalize()


def local_time(stamp, fmt="%a %d %b %H:%M"):
    if not stamp:
        return ""
    try:
        # Before Python 3.11, only a fraction of 3 or 6 digits can be read.
        whole_seconds = re.sub(r"\.\d+", "", stamp).replace("Z", "+00:00")
        return datetime.fromisoformat(whole_seconds).astimezone().strftime(fmt)
    except ValueError:
        return stamp


def estimate(shipment):
    days = [local_time(stamp, "%a %d %b") for stamp in (shipment.due_from, shipment.due_to)]
    return " – ".join(dict.fromkeys(filter(None, days)))


def event_line(event):
    location = (event.location or "").strip()
    message = (event.message or "").strip()
    return (
        f"- **{local_time(event.at)}** {humanise(event.status)}"
        + (f" · {location}" if location else "")
        + (f" — {message}" if message else "")
    )


def eta(shipment):
    if shipment.delivered_at:
        return f"Delivered {local_time(shipment.delivered_at)}"
    due = estimate(shipment)
    return f"Due {due}" if due else ""


def summary(courier, shipment, saved_at):
    when = eta(shipment)
    lines = [
        f"**Courier:** {courier.name}" + (f" ({shipment.carrier})" if shipment.carrier else ""),
        f"**Status:** {humanise(shipment.status)}",
        f"**{when}**" if when else "",
        f"**Route:** {shipment.route}" if shipment.route else "",
        f"**Parcels:** {shipment.parcels}" if shipment.parcels else "",
        f"**Updated:** {local_time(saved_at)}" if saved_at else "",
    ]
    # Markdown's hard line breaks, since it draws a bare newline as a space.
    return "\\\n".join(filter(None, lines))


def shipment_data(courier, reference, shipment):
    """What a row sends back to save it, and the history file keeps; `load_shipment` reads it."""
    return {"courier": courier.key, "reference": reference, "shipment": asdict(shipment)}


def load_shipment(data):
    fields = data["shipment"]
    return Shipment(**{**fields, "events": [Event(**event) for event in fields["events"]]})


def remove_action(reference):
    return {
        "invoke": "remove",
        "title": "Remove from history",
        "confirm": f"Remove {reference} from history?",
    }


def markdown_panel(title, text):
    return {"title": title, "format": "markdown", "text": text}


def shipment_row(data):
    """What a shipment's row shows, whether just looked up or saved."""
    courier = COURIERS[data["courier"]]
    shipment = load_shipment(data)
    # Launcher cuts off the start of a long subtitle, so the rest is only in the detail.
    when = local_time(shipment.delivered_at) or eta(shipment)
    events = sorted(shipment.events, key=lambda event: event.at or "", reverse=True)
    return {
        "title": f"{data['reference']} · {humanise(shipment.status)}",
        "subtitle": " · ".join(filter(None, [courier.name, when])),
        "detail": [
            markdown_panel("Shipment", summary(courier, shipment, data.get("saved_at"))),
            markdown_panel("History", "\n".join(map(event_line, events)) or "No events yet."),
        ],
    }


def shipment_item(data, saved):
    reference = data["reference"]
    url = COURIERS[data["courier"]].track_url(reference)
    history_action = remove_action(reference) if entry_key(data) in saved else {"invoke": "save", "title": "Save to history"}
    return {
        **shipment_row(data),
        "icon": "search",
        "action": {"open_url": url},
        "actions": [{"copy": reference}, {"copy": url}, history_action],
        "data": data,
    }


def history_item(entry):
    reference = entry["reference"]
    courier = COURIERS[entry["courier"]]
    url = courier.track_url(reference)
    return {
        **shipment_row(entry),
        "icon": "clock",
        "action": {"fill": courier.query(reference)},
        "actions": [{"open_url": url}, {"copy": reference}, {"copy": url}, remove_action(reference)],
        "data": entry,
    }


def now():
    return datetime.now().astimezone()


def history_entry(data):
    stamp = now().isoformat(timespec="seconds")
    return {**data, "saved_at": stamp, "checked_at": stamp}


def needs_refresh(entry):
    age = now() - datetime.fromisoformat(entry["checked_at"])
    return not entry["shipment"]["delivered_at"] and age > REFRESH_AFTER


def refresh_entry(entry):
    courier = COURIERS[entry["courier"]]
    # A courier that didn't answer, or no longer knows the shipment, isn't asked again straight away either.
    unchanged = {**entry, "checked_at": now().isoformat(timespec="seconds")}
    try:
        shipments = fetch(courier, entry["reference"], REFRESH_TIMEOUT)
        found = [shipment_data(courier, entry["reference"], shipment) for shipment in shipments]
        return next((history_entry(data) for data in found if entry_key(data) == entry_key(entry)), unchanged)
    except (OSError, ValueError):
        return unchanged


def refresh_history(entries, pending):
    refreshed = {entry_key(entry): entry for entry in map_concurrently(refresh_entry, pending)}

    def merge(items):
        return [refreshed.get(entry_key(item), item) for item in items]

    try:
        update_history(merge)
    except OSError:
        pass
    return merge(entries)


def history_items(entries):
    if not entries:
        return [{"title": "No saved shipments yet", "subtitle": "Look up a reference and press ⌘K to save it", "icon": "clock", "action": "nothing"}]
    return [history_item(entry) for entry in entries]


def handle_invoke(request):
    contribution = request.get("contribution")
    data = request.get("data") or {}
    if not data:
        return {"error": "Missing shipment"}

    def others(entries):
        return [entry for entry in entries if entry_key(entry) != entry_key(data)]

    if contribution == "save":
        update_history(lambda entries: [history_entry(data), *others(entries)])
        return {"action": "nothing"}

    if contribution == "remove":
        return {"items": history_items(update_history(others))}

    return {"error": f"Unknown action: {contribution}"}


def look_up(couriers, reference):
    """What the couriers know of the reference, and a message for each that couldn't answer."""

    def ask(courier):
        try:
            return [shipment_data(courier, reference, shipment) for shipment in fetch(courier, reference, LOOKUP_TIMEOUT)], None
        except (OSError, ValueError) as error:
            return [], f"{courier.name} lookup failed: {error}"

    answers = map_concurrently(ask, couriers)
    return [data for found, _ in answers for data in found], [failure for _, failure in answers if failure]


def likely_couriers(reference, wordlike=False):
    def fits(courier):
        shapes = [courier.reference, wordlike and courier.wordlike_reference]
        return any(shape and shape.fullmatch(reference) for shape in shapes)

    return list(filter(fits, COURIERS.values()))


def found_items(found):
    saved = {entry_key(entry) for entry in load_history()}
    return [shipment_item(data, saved) for data in found]


def lookup_items(rounds, reference, suggestions=()):
    """Asks each round of couriers only if the ones before found nothing, then suggests couriers to ask by name."""
    failures = []
    for couriers in rounds:
        found, failed = look_up(couriers, reference)
        if found:
            return found_items(found)
        failures += failed
    if failures:
        items = [{"title": failure, "icon": "warning", "action": "nothing"} for failure in failures]
    else:
        names = ", ".join(courier.name for couriers in rounds for courier in couriers)
        items = [{"title": f"No shipment found for {reference}", "subtitle": f"Asked {names}", "icon": "warning", "action": "nothing"}]
    return items + courier_items(suggestions, reference)


def courier_items(couriers, reference):
    return [
        {
            "title": f"Try {courier.name}",
            "subtitle": courier.query(reference),
            "icon": "search",
            "action": {"fill": courier.query(reference)},
        }
        for courier in couriers
    ]


def handle_reference(query):
    reference = query.upper()
    # Unprompted, so only a hit is worth showing.
    found, _ = look_up(likely_couriers(reference), reference)
    return found_items(found)


def handle_track(query, show_early):
    """Its items, first passing `show_early` any worth showing while couriers are asked."""
    first, _, rest = query.partition(" ")
    named = COURIERS.get(first.lower())
    reference = (rest if named else query).strip().upper()

    min_chars = MIN_LOOKUP_CHARS if named else MIN_UNNAMED_LOOKUP_CHARS
    if len(reference) < min_chars:
        entries = [
            entry for entry in load_history()
            if reference in entry["reference"] and (not named or entry["courier"] == named.key)
        ]
        if reference and not entries:
            return [{"title": f"No saved shipment matches {reference}", "subtitle": f"Type {min_chars} characters to look it up", "icon": "clock", "action": "nothing"}]
        pending = list(filter(needs_refresh, entries))
        if pending:
            show_early(history_items(entries))
            entries = refresh_history(entries, pending)
        return history_items(entries)
    if named:
        return lookup_items([[named]], reference)
    likely = likely_couriers(reference, wordlike=True)
    others = [courier for courier in COURIERS.values() if courier not in likely]
    return lookup_items(
        [likely, [courier for courier in others if courier.default]],
        reference,
        suggestions=[courier for courier in others if not courier.default],
    )


def main():
    request = json.loads(sys.stdin.readline())
    os.chdir(request["context"]["data_directory"])
    query = request.get("query", "").strip()

    def reply(answer):
        print(json.dumps({"id": request["id"], **answer}), flush=True)

    def show(items, partial=False):
        # The prefix or a reference's format leaves nothing else the query could mean, so System Settings' Trackpad stays below.
        reply({"items": [{**item, "relevance": 100} for item in items], "partial": partial})

    if request.get("method") == "invoke":
        reply(handle_invoke(request))
    elif request.get("contribution") == "reference":
        show(handle_reference(query))
    else:
        show(handle_track(query, show_early=lambda items: show(items, partial=True)))


if __name__ == "__main__":
    main()
