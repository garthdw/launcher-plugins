#!/usr/bin/env python3
import html
import json
import os
import re
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# The reference provider runs on ordinary launcher queries, so slow imports that only lookups and saves need are made there.

PREFIX = "track "
# Parcelninja refuses urllib's default.
USER_AGENT = "parcel-tracker/1.0"
MIN_LOOKUP_CHARS = 4
LOOKUP_TIMEOUT = 8
REFRESH_TIMEOUT = 4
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


@dataclass(frozen=True, kw_only=True)
class Shiplogic(Courier):
    """A courier whose customer portal runs on Shiplogic."""

    portal: str
    provider_id: int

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
    except (json.JSONDecodeError, OSError):
        return []
    return entries if isinstance(entries, list) else []


def save_history(entries):
    import tempfile

    fd, tmp_path = tempfile.mkstemp(dir=HISTORY_PATH.parent, prefix=".history.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, HISTORY_PATH)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def entry_key(entry):
    return entry.get("courier"), entry.get("reference")


def humanise(status):
    return (status or "unknown").replace("-", " ").capitalize()


def local_time(stamp, fmt="%a %d %b %H:%M"):
    if not stamp:
        return ""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime(fmt)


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


def shipment_data(courier, reference, shipment):
    status = humanise(shipment.status)
    delivered = local_time(shipment.delivered_at)
    due = estimate(shipment)
    eta = f"Delivered {delivered}" if delivered else (f"Due {due}" if due else "")
    events = sorted(shipment.events, key=lambda event: event.at or "", reverse=True)
    summary = [
        f"**Courier:** {courier.name}" + (f" ({shipment.carrier})" if shipment.carrier else ""),
        f"**Status:** {status}",
        f"**{eta}**" if eta else "",
        f"**Route:** {shipment.route}" if shipment.route else "",
        f"**Parcels:** {shipment.parcels}" if shipment.parcels else "",
    ]
    return {
        "courier": courier.key,
        "reference": reference,
        "status": status,
        "delivered": bool(delivered),
        "eta": eta,
        "route": shipment.route,
        # Markdown's hard line breaks, since it draws a bare newline as a space.
        "summary": "\\\n".join(filter(None, summary)),
        "history": "\n".join(map(event_line, events)),
    }


def remove_action(reference):
    return {
        "invoke": "remove",
        "title": "Remove from history",
        "confirm": f"Remove {reference} from history?",
    }


def markdown_panel(title, text):
    return {"title": title, "format": "markdown", "text": text}


def shipment_item(data, saved):
    reference = data["reference"]
    courier = COURIERS[data["courier"]]
    url = courier.track_url(reference)
    history_action = remove_action(reference) if entry_key(data) in saved else {"invoke": "save", "title": "Save to history"}
    return {
        "title": f"{reference} · {data['status']}",
        "subtitle": " · ".join(filter(None, [courier.name, data["eta"], data["route"]])),
        "icon": "search",
        "relevance": 95,
        "action": {"open_url": url},
        "actions": [{"copy": reference}, {"copy": url}, history_action],
        "data": data,
        "detail": [
            markdown_panel("Shipment", data["summary"]),
            markdown_panel("History", data["history"] or "No events yet."),
        ],
    }


def history_entry(data):
    return {**data, "saved_at": datetime.now().astimezone().isoformat(timespec="seconds")}


def refresh_entry(entry):
    courier = COURIERS[entry["courier"]]
    try:
        shipments = courier.fetch(entry["reference"], REFRESH_TIMEOUT)
        return history_entry(shipment_data(courier, entry["reference"], shipments[0])) if shipments else entry
    except (OSError, ValueError):
        return entry


def refresh_history(entries):
    pending = [entry for entry in entries if not entry.get("delivered")]
    if not pending:
        return entries
    refreshed = {entry_key(entry): entry for entry in map_concurrently(refresh_entry, pending)}

    def merge(items):
        return [refreshed.get(entry_key(item), item) for item in items]

    # Reload so a shipment saved or removed during the lookups isn't undone.
    current = load_history()
    updated = merge(current)
    if updated != current:
        try:
            save_history(updated)
        except OSError:
            pass
    return merge(entries)


def history_items(entries):
    if not entries:
        return [{"title": "No saved shipments yet", "subtitle": "Look up a reference and press ⌘K to save it", "icon": "clock", "action": "nothing"}]
    items = []
    for index, entry in enumerate(entries):
        reference = entry["reference"]
        courier = COURIERS[entry["courier"]]
        url = courier.track_url(reference)
        subtitle = [courier.name, entry["eta"], entry["route"], f"Updated {local_time(entry['saved_at'])}"]
        detail = [markdown_panel("Shipment (saved)", entry["summary"])]
        if entry["history"]:
            detail.append(markdown_panel("History", entry["history"]))
        items.append({
            "title": f"{reference} · {entry['status']}",
            "subtitle": " · ".join(filter(None, subtitle)),
            "icon": "clock",
            "relevance": max(50, 90 - index),
            "action": {"fill": courier.query(reference)},
            "actions": [{"open_url": url}, {"copy": reference}, {"copy": url}, remove_action(reference)],
            "data": {"courier": courier.key, "reference": reference},
            "detail": detail,
        })
    return items


def handle_invoke(request):
    contribution = request.get("contribution")
    data = request.get("data") or {}
    if data.get("courier") not in COURIERS or not data.get("reference"):
        return {"error": "Missing courier or tracking reference"}
    others = [entry for entry in load_history() if entry_key(entry) != entry_key(data)]

    if contribution == "save":
        save_history([history_entry(data), *others])
        return {"action": "nothing"}

    if contribution == "remove":
        save_history(others)
        return {"items": history_items(others)}

    return {"error": f"Unknown action: {contribution}"}


def look_up(couriers, reference):
    """What the couriers know of the reference, and a message for each that couldn't answer."""

    def ask(courier):
        try:
            return [shipment_data(courier, reference, shipment) for shipment in courier.fetch(reference, LOOKUP_TIMEOUT)], None
        except (OSError, ValueError) as error:
            return [], f"{courier.name} lookup failed: {error}"

    answers = map_concurrently(ask, couriers)
    return [data for found, _ in answers for data in found], [failure for _, failure in answers if failure]


def likely_couriers(reference, wordlike=False):
    return [
        courier
        for courier in COURIERS.values()
        if (courier.reference and courier.reference.fullmatch(reference))
        or (wordlike and courier.wordlike_reference and courier.wordlike_reference.fullmatch(reference))
    ]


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
            "relevance": 70 - index,
            "action": {"fill": courier.query(reference)},
        }
        for index, courier in enumerate(couriers)
    ]


def handle_reference(query):
    reference = query.upper()
    # Unprompted, so only a hit is worth showing.
    found, _ = look_up(likely_couriers(reference), reference)
    return found_items(found)


def handle_track(query):
    first, _, rest = query.partition(" ")
    named = COURIERS.get(first.lower())
    reference = (rest if named else query).strip().upper()

    if len(reference) < MIN_LOOKUP_CHARS:
        return history_items(refresh_history([
            entry for entry in load_history()
            if reference in entry["reference"] and (not named or entry["courier"] == named.key)
        ]))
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
    if request.get("method") == "invoke":
        reply = handle_invoke(request)
    else:
        handle = handle_reference if request.get("contribution") == "reference" else handle_track
        reply = {"items": handle(request.get("query", "").strip())}
    print(json.dumps({"id": request["id"], **reply}))


if __name__ == "__main__":
    main()
