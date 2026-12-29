"""Several GRIB messages of one file in one request (NOMADS refuses clients that ask too often)."""
import contextlib
import io
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from public_charts import grib_stage, sources


def message(size, fill):
    return b"GRIB" + b"\0"*4 + size.to_bytes(8, "big") + bytes([fill])*(size-20) + b"7777"


class Session:
    def __init__(self, body, status=206):
        self.body, self.status, self.asked, self.headers = body, status, [], {}

    def get(self, url, headers=None, **kwargs):
        first, last = map(int, headers["Range"].removeprefix("bytes=").split("-"))
        self.asked.append((first, last))
        return SimpleNamespace(status_code=self.status, raw=None, content=self.body[first:last+1], close=lambda: None,
                               headers={"Content-Range": f"bytes {first}-{last}/{len(self.body)}"},
                               raise_for_status=lambda: None)


class Joined(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.client = sources.HttpCache(folder.name)
        self.body = b"".join(message(100, n) for n in range(10))
        self.client.session = self.session = Session(self.body)
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def spans(self, *numbers):
        return [(n*100, n*100+99) for n in numbers]

    def test_neighbours_come_in_one_request_and_are_read_one_by_one(self):
        self.client.get_joined("https://x/a.grib2", self.spans(0, 1, 3, 8), gap=100)
        self.assertEqual(self.session.asked, [(0, 399)], "a lone message is left to get")
        for n in (0, 1, 3):
            self.assertEqual(self.client.get("https://x/a.grib2", self.spans(n)[0]), message(100, n))
        self.assertEqual(len(self.session.asked), 1)
        self.assertEqual([record["range"] for record in self.client.records], [[0, 99], [100, 199], [300, 399]])
        self.client.get("https://x/a.grib2", self.spans(2)[0])
        self.assertEqual(len(self.session.asked), 2, "the message in the gap was not asked for")

    def test_what_is_there_is_not_asked_again_and_a_request_stays_small(self):
        self.client.get_joined("https://x/a.grib2", self.spans(0, 1), gap=0)
        self.client.get_joined("https://x/a.grib2", self.spans(0, 1, 2, 3, 4, 5), gap=0, limit=200)
        self.assertEqual(self.session.asked, [(0, 199), (200, 399), (400, 599)])

    def test_a_message_that_is_not_there_yet_keeps_none_of_them(self):
        self.session.body = self.body[:150] + b"\0"*850
        with self.assertRaises(sources.NotReady):
            self.client.get_joined("https://x/a.grib2", self.spans(0, 1))
        self.assertEqual(list(self.client.root.iterdir()), [])

    def test_a_refusal_is_reported_as_before(self):
        self.session.status = 302
        with self.assertRaises(sources.SourceDeferred) as raised:
            self.client.get_joined("https://x/a.grib2", self.spans(0, 1))
        self.assertEqual(raised.exception.reason, "source_redirect")

    def test_aigfs_joins_its_messages_and_leaves_out_what_the_charts_staged(self):
        index = "\n".join(f"{n+1}:{n*100}:d=2026122906:TMP:{level} mb:24 hour fcst:"
                          for n, level in enumerate((1000, 925, 850, 700, 600, 500, 400, 300)))
        wanted = {"temperature_1000", "temperature_925", "temperature_850", "temperature_500"}
        for model, held, asked in (("aigfs", None, [(0, 599)]), ("aigfs", "temperature_500", [(0, 299)]), ("gfs", None, [])):
            provider = sources.Provider(model, self.client)
            with patch.object(self.client, "get_joined", wraps=self.client.get_joined) as joined, \
                    patch.object(provider, "_inventory", return_value=index.encode()), \
                    patch.object(sources, "decode_message", side_effect=lambda *a: a[-1]), \
                    patch.object(grib_stage, "held", side_effect=lambda *a: a[-1] == held):
                url = f"https://x/{model}{held}.grib2"
                self.session.asked.clear()
                self.assertEqual(set(provider._noaa_file(url, "2026122906", 24, wanted)), wanted)
            self.assertEqual((self.session.asked, joined.called), (asked, model == "aigfs"))


if __name__ == "__main__":
    unittest.main()
