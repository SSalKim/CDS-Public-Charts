"""The guidance leaves APIHUB alone for a while when this machine cannot connect to it."""
import tempfile
import unittest
from types import SimpleNamespace

import requests

from public_charts import apihub_aux, sources
from public_charts.meteogram import ecmwf_kma, kim_api

URL = "https://apihub.kma.go.kr/api"
OTHER = "https://apihub-pub.kma.go.kr/api"


class Session:
    def __init__(self, error=requests.exceptions.ConnectTimeout("https://apihub/?authKey=SECRET")):
        self.error, self.asked = error, 0

    def get(self, url, **request):
        self.asked += 1
        if self.error:
            raise self.error
        return SimpleNamespace(status_code=200, content=b"", close=lambda: None)


class Reach(unittest.TestCase):
    def setUp(self):
        self.time, self.events = [100.], []
        self.reach = apihub_aux.Reach(clock=lambda: self.time[0], emit=self.events.append)

    def test_three_failed_connections_rest_one_host_until_it_answers(self):
        session = Session()
        for _ in range(3):
            with self.assertRaises(requests.exceptions.ConnectTimeout):
                self.reach.get(session, URL)
        with self.assertRaises(sources.SourceDeferred):
            self.reach.get(session, URL)
        self.assertEqual(session.asked, 3)
        self.assertEqual([event["host"] for event in self.events], ["apihub.kma.go.kr"])
        with self.assertRaises(requests.exceptions.ConnectTimeout):
            self.reach.get(session, OTHER)          # the other host is asked for itself
        self.time[0] += self.reach.REST_SECONDS
        with self.assertRaises(requests.exceptions.ConnectTimeout):
            self.reach.get(session, URL)            # one request finds it still out of reach
        with self.assertRaises(sources.SourceDeferred):
            self.reach.get(session, URL)
        self.time[0] += self.reach.REST_SECONDS
        session.error = None
        for _ in range(2):
            self.assertEqual(self.reach.get(session, URL).status_code, 200)

    def test_an_answer_or_another_error_does_not_add_up(self):
        for error in (requests.exceptions.ConnectTimeout(), requests.exceptions.ConnectTimeout(), None,
                      requests.exceptions.ConnectTimeout(), requests.exceptions.ReadTimeout(),
                      requests.exceptions.ReadTimeout(), requests.exceptions.ConnectTimeout()):
            try:
                self.reach.get(Session(error), URL)
            except requests.RequestException:
                pass
        self.assertFalse(self.reach.resting("apihub.kma.go.kr"))

    def test_kim_and_ecmwf_stop_trying_and_wait_for_the_next_visit(self):
        for make in (lambda session, reach: kim_api.KimApi(session, "SECRET", sleep=lambda _: None, reach=reach),
                     lambda session, reach: ecmwf_kma.KmaEcmwfFiles(session, "SECRET", tempfile.gettempdir(),
                                                                    sleep=lambda _: None, emit=lambda _: None, reach=reach)):
            reach, session = apihub_aux.Reach(emit=lambda _: None), Session()
            client = make(session, reach)
            for lead in range(4):
                with self.assertRaises(sources.SourceDeferred) as raised:
                    client.get("2026122912", lead, *(["t2m"] if isinstance(client, kim_api.KimApi) else []))
                self.assertNotIn("SECRET", str(raised.exception))
            self.assertEqual(session.asked, 3)
            session = Session()
            with self.assertRaises(sources.SourceDeferred):     # without it every request is tried as before
                make(session, None).get("2026122912", 0, *(["t2m"] if isinstance(client, kim_api.KimApi) else []))
            self.assertEqual(session.asked, 4 if isinstance(client, kim_api.KimApi) else 3)


if __name__ == "__main__":
    unittest.main()
