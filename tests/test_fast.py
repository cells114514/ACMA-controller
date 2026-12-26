import importlib.util
import socket
import tempfile
import threading
import time
import unittest

from acma_controller.fast import Frame
from acma_controller.sdk import Controller

PIL = importlib.util.find_spec("PIL")
HV = importlib.util.find_spec("hv_duplex")


class Guest:
    def __init__(self):
        self.clicks = []
        self.pause = None
        self.lose_readback = False
        self.ambiguous = False

    def prepare_transport(self):
        return {}

    def pointer_probe(self, args, source):
        return {"confirmed": source["points"] == [[40, 40]]}

    def window_transition_probe(self, target, candidate_hwnd):
        raise AssertionError("No window transition expected")

    def cua(self, tool, args):
        if tool == "get_window_state":
            if self.lose_readback and self.clicks:
                return {"error": "Injected loss of readback"}
            return dict(pid=10, window_id=20, elements_complete=True, truncated=False,
                        elements=[dict(label="View", role="TabItem", element_token="tab",
                                       frame=dict(x=20, y=30, w=40, h=20))]*(2 if self.ambiguous else 1))
        if tool == "list_windows" and self.pause:
            self.pause()
        if tool == "click":
            self.clicks.append(args)
            return {"effect": "confirmed"}
        return {}


class Feed:
    def __init__(self, vm_id):
        self.vm_id = vm_id
        self.seq = 0
        self.lag = 0
        self.win = 20
        self.stop = threading.Event()
        self.color = "red"

    def read(self):
        from PIL import Image
        if self.stop.wait(.01):
            raise EOFError()
        self.seq += 1
        return Frame(self.seq, time.monotonic()-self.lag, 10, self.win,
                     Image.new("RGB", (128, 96), self.color))

    def close(self):
        self.stop.set()


@unittest.skipUnless(PIL, "Install fast extra")
class FastTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.guest = Guest()
        self.c = Controller(backend=self.guest, directory=tmp.name)
        self.c.start()
        self.addCleanup(self.c.close)
        self.c.resume()
        self.feed = Feed(self.c.config.vm_id)
        self.calls = 0

    def locate(self, image, goal):
        self.calls += 1
        return 40, 40

    def submit(self, session):
        return session.submit(pid=10, window_id=20, label="View", goal="Click View", seconds=3)

    def test_shadow_is_default(self):
        with self.c.fast(self.feed, self.locate) as session:
            self.assertFalse(self.submit(session).result(4)["dispatched"])
        self.assertEqual(self.guest.clicks, [])

    def test_ledger_cache_and_independent_read(self):
        with self.c.fast(self.feed, self.locate, execute=True) as session:
            for cached in (False, True):
                r = self.submit(session).result(4)
                self.assertEqual(r["action"]["state"], "succeeded", r)
                self.assertEqual(r["candidate"]["cache_hit"], cached)
                self.assertEqual(r["readback"]["state"], "succeeded")
                self.assertEqual(r["readback"]["task_id"], r["action"]["task_id"])
                self.assertEqual(self.c.status(r["action"]["id"])["spec"]["fast"], r["candidate"])
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.guest.clicks), 2)
        self.assertEqual(self.guest.clicks[0]["element_token"], "tab")
        self.assertFalse(session.reader.is_alive())

    def test_pause_at_last_window_query(self):
        self.guest.pause = lambda: self.c.control("pause")
        with self.c.fast(self.feed, self.locate, execute=True) as session:
            r = self.submit(session).result(4)
            self.assertEqual(r["action"]["state"], "refused")
            self.assertFalse(r["action"]["result"]["dispatched"])
        self.assertFalse(self.guest.clicks)

    def test_wrong_window_and_stale(self):
        for win, lag in [(21, 0), (20, 2)]:
            feed = Feed(self.c.config.vm_id)
            feed.win, feed.lag = win, lag
            with self.c.fast(feed, self.locate, execute=True) as session:
                with self.assertRaises(ValueError):
                    self.submit(session).result(4)
        self.assertFalse(self.guest.clicks)

    def test_stream_continues_during_model_and_rejects_changed_patch(self):
        def slow(image, goal):
            self.feed.color = "blue"
            with session.condition:
                self.assertTrue(session.condition.wait_for(
                    lambda: session.latest.image.getpixel((0, 0)) == (0, 0, 255), 1))
            return 40, 40
        with self.c.fast(self.feed, slow, execute=True) as session:
            with self.assertRaisesRegex(ValueError, "Target changed"):
                self.submit(session).result(4)
        self.assertFalse(self.guest.clicks)

    def test_lost_readback_invalidates_without_retry(self):
        self.guest.lose_readback = True
        with self.c.fast(self.feed, self.locate, execute=True) as session:
            result = self.submit(session).result(4)
            self.assertEqual(result["action"]["state"], "succeeded")
            self.assertIn("readback_error", result)
            self.assertFalse(result["retry_action"])
            with self.assertRaises(ValueError):
                self.submit(session)
        self.assertEqual(len(self.guest.clicks), 1)

    def test_ambiguous_element_and_off_target(self):
        for ambiguous in (True, False):
            self.guest.ambiguous = ambiguous
            with self.c.fast(Feed(self.feed.vm_id), lambda im, goal: (80, 60), execute=True) as session:
                with self.assertRaisesRegex(ValueError, "one named" if ambiguous else "missed"):
                    self.submit(session).result(4)
        self.assertFalse(self.guest.clicks)

    def test_sequence_gap_closes_admission(self):
        self.feed.seq = 1
        with self.c.fast(self.feed, self.locate, execute=True) as session:
            with self.assertRaises(ValueError):
                self.submit(session).result(4)
            self.assertTrue(session.closed)
        self.assertFalse(self.guest.clicks)

    def test_generation_replaced_on_resume(self):
        with self.c.fast(self.feed, self.locate) as session:
            self.c.control("pause")
            self.c.resume()
            with self.assertRaises(ValueError):
                self.submit(session)
        with self.c.fast(Feed(self.feed.vm_id), self.locate) as new:
            self.assertNotEqual(new.generation, session.generation)
            self.assertFalse(self.submit(new).result(4)["candidate"]["cache_hit"])

    @unittest.skipUnless(HV, "Requires hv-duplex")
    def test_wire_to_worker(self):
        from acma_controller.fast_hv import HyperVSource, serve
        from PIL import Image
        host, guest = socket.socketpair()
        def run():
            with guest:
                try:
                    serve(guest, lambda: (10, 20, Image.new("RGB", (128, 96), "red")))
                except (OSError, EOFError):
                    pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        source = HyperVSource(self.feed.vm_id, host)
        with self.c.fast(source, self.locate, execute=True) as session:
            self.assertEqual(self.submit(session).result(4)["action"]["state"], "succeeded")
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.guest.clicks), 1)

@unittest.skipUnless(PIL and HV, "Requires fast extra and hv-duplex")
class FrameTests(unittest.TestCase):
    def test_delta_unchanged_and_focus_reset(self):
        from PIL import Image
        from acma_controller.fast_hv import HyperVSource, serve
        host, guest = socket.socketpair()
        host.settimeout(2)
        red = Image.new("RGB", (128, 96), "red")
        changed = red.copy()
        changed.paste("blue", (64, 0, 96, 32))
        samples = iter([(1, 2, red), (1, 2, changed), (1, 2, changed), (1, 3, changed)])

        def run():
            with guest:
                try:
                    serve(guest, lambda: next(samples))
                except (EOFError, OSError):
                    pass
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        source = HyperVSource("test", host, fps=30)
        try:
            first, second, third, fourth = [source.read() for _ in range(4)]
            self.assertGreater(first.image.getpixel((80, 16))[0], 240)
            self.assertGreater(second.image.getpixel((80, 16))[2], 240)
            self.assertEqual(first.image.getpixel((1, 1)), second.image.getpixel((1, 1)))
            self.assertEqual(second.image.tobytes(), third.image.tobytes())
            self.assertGreater(third.captured, second.captured)
            self.assertEqual(fourth.window_id, 3)
        finally:
            source.close()
            thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_delta_without_baseline(self):
        from acma_controller.fast_hv import HyperVSource, WINDOW, VERSION
        from hv_duplex import wire
        host, guest = socket.socketpair()
        with host, guest:
            guest.sendall(wire.pack(wire.DATA, 1, VERSION,
                                    payload=WINDOW.pack(1, 2, 128, 96, 0, 0, 0, 0)))
            with self.assertRaisesRegex(ValueError, "baseline"):
                HyperVSource("test", host).read()
