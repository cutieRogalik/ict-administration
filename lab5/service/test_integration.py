import json
import threading
import unittest

from http.server import ThreadingHTTPServer
from urllib.request import urlopen
from urllib.error import HTTPError

from app import Handler


class TestAPI(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), Handler
        )

        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

        cls.thread = threading.Thread(
            target=cls.server.serve_forever,
            daemon=True
        )

        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_health(self):
        with urlopen(self.url + "/health") as response:
            data = json.loads(response.read())

            self.assertEqual(response.status, 200)
            self.assertEqual(data["status"], "ok")

    def test_add(self):
        with urlopen(self.url + "/add?a=10&b=20") as response:
            data = json.loads(response.read())

            self.assertEqual(data["result"], 30)

    def test_invalid_parameters(self):
        with self.assertRaises(HTTPError) as error:
            urlopen(self.url + "/add?a=abc&b=20")

        self.assertEqual(error.exception.code, 400)

    def test_not_found(self):
        with self.assertRaises(HTTPError) as error:
            urlopen(self.url + "/unknown")

        self.assertEqual(error.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
