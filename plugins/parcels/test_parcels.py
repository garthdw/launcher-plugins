"""Runs with `uv run registry.py test BASE`, or `python3 -B -m unittest discover -s plugins/parcels`. Uses no network."""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from datetime import timedelta
from http.client import IncompleteRead
from pathlib import Path
from unittest import mock

import parcels


def shipment(number=1, status="collected"):
    # Shiplogic leaves out the zeros that end a fraction.
    event = {"date": "2026-12-21T05:40:00.12345Z", "status": status}
    return {"shipment_id": number, "status": status, "tracking_events": [event]}


def found(*shipments):
    return {"shipments": list(shipments)}


def titles(items):
    return [item["title"] for item in items]


class ParcelsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.data_directory = folder.name
        self.history = Path(folder.name, "history.json")
        # What each courier answers, by part of its address; the others don't know the reference.
        self.answers = {}
        self.asked = []
        patch = mock.patch.object(parcels, "get", self.get)
        patch.start()
        self.addCleanup(patch.stop)

    def get(self, url, _params, _timeout):
        self.asked.append(url)
        answer = next((answer for part, answer in self.answers.items() if part in url), None)
        if isinstance(answer, Exception):
            raise answer
        return None if answer is None else json.dumps(answer).encode()

    def replies(self, **request):
        self.asked.clear()
        line = json.dumps({"id": 1, "context": {"data_directory": self.data_directory}, **request})
        output = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(line)), contextlib.redirect_stdout(output):
            parcels.main()
        return [json.loads(reply) for reply in output.getvalue().splitlines()]

    def query(self, text, contribution="track"):
        return self.replies(method="query", contribution=contribution, query=text)[-1]["items"]

    def invoke(self, contribution, item):
        return self.replies(method="invoke", contribution=contribution, data=item["data"])[-1]

    def save_one(self, minutes_ago=0):
        self.answers = {"thecourierguy": found(shipment())}
        self.invoke("save", self.query("tcg T000012345678")[0])
        self.make_older(minutes_ago)

    def make_older(self, minutes):
        entries = json.loads(self.history.read_text())
        for entry in entries:
            entry["checked_at"] = (parcels.now() - timedelta(minutes=minutes)).isoformat()
        self.history.write_text(json.dumps(entries))

    def test_a_reference_is_looked_up_unprompted_only_when_its_format_fits(self):
        self.answers = {"thecourierguy": found(shipment())}
        self.assertEqual(titles(self.query("t000012345678", "reference")), ["T000012345678 · Collected"])
        self.assertEqual(self.query("ordinary words", "reference"), [])
        self.assertEqual(self.asked, [])

    def test_couriers_are_asked_only_about_whole_references(self):
        for text in ("fast", "t0000"):
            with self.subTest(text):
                self.assertEqual(titles(self.query(text)), [f"No saved shipment matches {text.upper()}"])
                self.assertEqual(self.asked, [])
        self.query("tcg abcd")
        self.assertEqual(len(self.asked), 1)

    def test_times_are_shown_as_people_write_them(self):
        self.answers = {"thecourierguy": found(shipment())}
        self.assertNotIn("2026-12-21T", json.dumps(self.query("tcg T000012345678")[0]["detail"]))

    def test_a_couriers_bad_answer_doesnt_hide_the_others(self):
        for bad in ({"message": "maintenance"}, [1], IncompleteRead(b"")):
            with self.subTest(bad):
                self.answers = {"fastway": found(shipment()), "bobgo": bad}
                self.assertEqual(titles(self.query("QQQQQQQ")), ["QQQQQQQ · Collected"])
                self.assertIn("Bob Go lookup failed", self.query("bobgo UAABC123")[0]["title"])

    def test_saved_parcels_show_before_they_are_refreshed(self):
        self.save_one(minutes_ago=10)
        self.answers = {"thecourierguy": found(shipment(status="out-for-delivery"))}
        early, last = self.replies(method="query", contribution="track", query="")
        self.assertEqual((early["partial"], titles(early["items"])), (True, ["T000012345678 · Collected"]))
        self.assertEqual((last["partial"], titles(last["items"])), (False, ["T000012345678 · Out for delivery"]))

    def test_a_refresh_waits_after_the_last_even_if_that_failed(self):
        self.save_one()
        self.query("")
        self.assertEqual(self.asked, [])
        for answer in (OSError("too many lookups"), None):
            with self.subTest(answer):
                self.answers = {"thecourierguy": answer}
                self.make_older(minutes=10)
                self.assertEqual(titles(self.query("")), ["T000012345678 · Collected"])
                self.assertEqual(len(self.asked), 1)
                self.query("T")
                self.assertEqual(self.asked, [])

    def test_shipments_sharing_a_reference_are_kept_apart(self):
        self.answers = {"thecourierguy": found(shipment(1, "delivered"), shipment(2))}
        first, second = self.query("tcg T000012345678")
        self.invoke("save", second)
        history_actions = [item["actions"][-1]["invoke"] for item in self.query("tcg T000012345678")]
        self.assertEqual(history_actions, ["save", "remove"])
        self.make_older(minutes=10)
        self.assertEqual(titles(self.query("")), ["T000012345678 · Collected"])
        self.invoke("save", first)
        rows = self.query("")
        self.assertEqual(len(rows), 2)
        self.assertEqual(titles(self.invoke("remove", rows[0])["items"]), titles(rows[1:]))

    def test_a_history_that_cant_be_read_is_kept(self):
        self.answers = {"thecourierguy": found(shipment())}
        item = self.query("tcg T000012345678")[0]
        for contents in (b'[{"courier": "tcg"},]', b"\xff\xfe", b"{}"):
            with self.subTest(contents):
                self.history.write_bytes(contents)
                with self.assertRaisesRegex(SystemExit, "Can't read history.json"):
                    self.invoke("save", item)
                self.assertEqual(self.history.read_bytes(), contents)

    def test_a_parcel_removed_as_a_refresh_saves_stays_removed(self):
        self.save_one(minutes_ago=10)
        request = {"contribution": "remove", "data": json.loads(self.history.read_text())[0]}
        removal = threading.Thread(target=parcels.handle_invoke, args=[request])
        save_history = parcels.save_history

        def save_as_it_is_removed(entries):
            if threading.current_thread() is not removal:
                removal.start()
                removal.join(0.2)
            save_history(entries)

        with mock.patch.object(parcels, "save_history", save_as_it_is_removed):
            self.query("")
            removal.join()
        self.assertEqual(json.loads(self.history.read_text()), [])


if __name__ == "__main__":
    unittest.main()
