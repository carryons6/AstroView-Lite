import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
import uuid

from helpers import application, wait_until
from astroview_lite.instance import InstanceServer, claim_or_forward, forward

application()

CLIENT = """
import json, sys
from PySide6.QtCore import QCoreApplication
app = QCoreApplication([])
from astroview_lite.instance import claim_or_forward
forwarded, server = claim_or_forward(json.loads(sys.argv[2]), sys.argv[1], wait_s=5.0)
print(json.dumps(forwarded))
"""


def unique_name():
    return f"AstroViewLiteTest-{os.getpid()}-{uuid.uuid4().hex[:8]}"


class InstanceTests(unittest.TestCase):
    def launch(self, name, paths):
        """A second launch, as from Explorer: a separate process."""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                   QT_QPA_PLATFORM="offscreen")
        process = subprocess.Popen([sys.executable, "-c", CLIENT, name, json.dumps(paths)], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   encoding="utf-8")
        # Keep serving events (the server answers) until the launch has finished.
        self.assertTrue(wait_until(lambda: process.poll() is not None, 30_000), "launch hung")
        out, err = process.communicate()
        self.assertEqual(process.returncode, 0, err)
        return json.loads(out)

    def test_second_launch_hands_over_its_files_once(self):
        name = unique_name()
        forwarded, server = claim_or_forward([], name)
        self.assertFalse(forwarded)
        self.assertIsNotNone(server)
        received = []
        server.pathsReceived.connect(received.append)
        paths = [r"C:\data\m 42.fits", "D:/é.fits"]
        self.assertTrue(self.launch(name, paths))
        self.assertTrue(wait_until(lambda: received, 5000))
        self.assertEqual(received, [paths])
        server.close()

    def test_no_window_means_no_forwarding(self):
        self.assertFalse(forward(["x.fits"], unique_name(), timeout_ms=200))

    def test_after_the_window_closes_the_next_launch_takes_over(self):
        name = unique_name()
        forwarded, server = claim_or_forward([], name)
        self.assertIsNotNone(server)
        server.close()
        forwarded, again = claim_or_forward([], name, wait_s=1.0)
        self.assertFalse(forwarded)
        self.assertIsNotNone(again)
        again.close()

    def test_malformed_message_is_ignored(self):
        name = unique_name()
        server = InstanceServer(name)
        self.assertTrue(server.listen())
        received = []
        server.pathsReceived.connect(received.append)
        from PySide6.QtNetwork import QLocalSocket
        socket = QLocalSocket()
        socket.connectToServer(name)
        self.assertTrue(socket.waitForConnected(2000))
        socket.write(b"not json\n")
        socket.flush()
        self.assertTrue(wait_until(lambda: received, 5000))
        self.assertEqual(received, [[]])  # treated as "just bring the window forward"
        socket.abort()
        server.close()


if __name__ == "__main__":
    unittest.main()
