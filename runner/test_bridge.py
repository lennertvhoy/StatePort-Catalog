import os
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge


class ModelBridgeTests(unittest.TestCase):
    def command(self, body):
        return bridge.model([sys.executable, "-IB", "-c", body], self.stop)

    def setUp(self):
        self.stop = threading.Event()

    def test_request_over_pipe_in_fresh_directory(self):
        f = self.command('import os,sys,time; time.sleep(.28); assert not os.listdir(); sys.stdout.buffer.write(sys.stdin.buffer.read())')
        prompt = 'Select "This is a test"\n' + 'é' * 90_000
        self.assertEqual(f(prompt), prompt)

    def test_private_output_is_omitted_from_errors(self):
        f = self.command("print('private words'); raise SystemExit(4)")
        with self.assertRaisesRegex(RuntimeError, r"^Local model command exited with status 4\.$"):
            f("test")

    def test_blank_response_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "no answer"):
            self.command("print()")("hello")

    def test_cancellation(self):
        f = self.command("import time; time.sleep(20)")
        timer = threading.Timer(.1, self.stop.set)
        timer.start()
        self.addCleanup(timer.join)
        with self.assertRaises(InterruptedError):
            f("test")
        with self.assertRaises(InterruptedError):
            f("test")


if __name__ == "__main__":
    unittest.main()
