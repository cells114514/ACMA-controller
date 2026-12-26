"""Real SDK, queue, reader and dispatcher over sockets. Only the guest is simulated."""
import importlib.util
import io
import socket
import tempfile
import threading
import unittest
import uuid

from acma_controller import Controller
from acma_controller.fast_native import NativeSource, _decode


class Bootstrap:
    def prepare_transport(self):
        return {}

    def cua(self, tool, args):
        if tool not in ("get_screen_size", "list_apps"):
            raise AssertionError("unexpected fallback")
        return {}


@unittest.skipUnless(importlib.util.find_spec("hv_duplex") and importlib.util.find_spec("PIL"),
                     "requires hv-duplex and Pillow")
class NativeTests(unittest.TestCase):
    def setUp(self):
        from hv_duplex import wire
        from PIL import Image
        self.wire = wire
        self.commands = []
        self.behavior = "normal"
        self.release = threading.Event()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c = Controller(directory=tmp.name, backend=Bootstrap())
        self.c.start()
        self.addCleanup(self.c.close)
        self.c.resume()
        ctrl, self.guest = socket.socketpair()
        data, self.stream = socket.socketpair()
        for channel in (ctrl, self.guest, data, self.stream):
            channel.settimeout(3)
            self.addCleanup(channel.close)
        buf = io.BytesIO()
        Image.new("RGB", (1024, 768), "red").save(buf, "JPEG")
        self.image = bytes([0])+buf.getvalue()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.src = NativeSource(self.c.config.vm_id, uuid.uuid4(), ctrl, data, target=(12, 34))
        self.session = self.c.fast(self.src, lambda image, goal: (40, 40), execute=True, max_age=2)
        self.addCleanup(self.session.close)
        self.addCleanup(self.release.set)

    def serve(self):
        w = self.wire
        seq = 0
        def send(command, payload):
            nonlocal seq
            seq += 1
            self.stream.sendall(w.pack(w.DATA, seq, command, w.micros(), w.micros(), payload))
        try:
            while True:
                op, index, prior, element, _, _ = w.receive(self.guest)
                stamp = w.micros()
                if op == 9:
                    if not seq:
                        send(0, self.image)
                    if prior:
                        self.commands.append((index, prior, element))
                        self.guest.sendall(w.pack(w.ACK, index, 12, stamp, w.micros()))
                        self.release.wait(2)
                        if self.behavior == "disconnect":
                            self.stream.close()
                            return
                        token = index-1 if self.behavior == "late" else index
                        if self.behavior != "silent":
                            send(0, bytes([254])+f"12|34|{token}|20012|50019|Vmlldw==|True".encode())
                    value = "True" if prior and self.behavior != "unchanged" else "False"
                    send(index, f"uia\n12|34|cGFpbnQ=|0\n50019|20|30|40|20|{value}|Vmlldw==\n".encode())
                    if prior:
                        continue
                self.guest.sendall(w.pack(w.ACK, index, 0, stamp, w.micros()))
                if op == w.QUIT:
                    return
        except (EOFError, OSError):
            pass

    def trial(self, behavior):
        self.behavior = behavior
        future = self.session.submit(pid=12, window_id=34, goal="View", label="View",
                                     expected_value="True", seconds=4)
        ack = self.src.acks.get(timeout=3)
        self.assertFalse(future.done())
        self.release.set()
        result = future.result(5)
        self.assertEqual(result["action"]["id"], ack["action_id"])
        self.assertEqual(result["action"]["state"], "unverified")
        self.assertEqual(len(self.commands), 1)
        return result

    def test_ack_then_independent_read(self):
        result = self.trial("normal")
        self.assertTrue(result["verified"] and result["event_matched"])
        self.assertEqual(result["readback"]["result"]["parent_action_id"], result["action"]["id"])

    def test_old_event_not_used(self):
        result = self.trial("late")
        self.assertFalse(result["event_matched"])
        self.assertTrue(result["verified"])

    def test_event_cannot_overrule_actual_state(self):
        result = self.trial("unchanged")
        self.assertFalse(result["verified"])
        self.assertTrue(self.session.closed)

    def test_lost_readback_cannot_resend(self):
        result = self.trial("disconnect")
        self.assertFalse(result.get("verified"))
        self.assertFalse(result["retry_action"])
        self.assertTrue(self.session.closed)

    def test_missing_event_uses_independent_read(self):
        result = self.trial("silent")
        self.assertFalse(result["event_matched"])
        self.assertTrue(result["verified"])

    def test_satisfied_target_never_sent(self):
        job = self.session.submit(pid=12, window_id=34, goal="View", label="View",
                                  expected_value="False")
        with self.assertRaisesRegex(ValueError, "already"):
            job.result(3)
        self.assertEqual(self.commands, [])

    def test_native_delta_order_and_refresh(self):
        from PIL import Image
        baseline = _decode(self.image, None)
        buf = io.BytesIO()
        Image.new("RGB", (1024, 64), "blue").save(buf, "JPEG")
        delta = bytes((1, 17))+buf.getvalue()
        with self.assertRaisesRegex(ValueError, "baseline"):
            _decode(delta, None)
        changed = _decode(delta, baseline)
        self.assertGreater(changed.getpixel((80, 80))[2], 240)
        self.assertEqual(changed.getpixel((10, 10)), baseline.getpixel((10, 10)))
        self.assertGreater(baseline.getpixel((80, 80))[0], 240)
        for tiles in ((2, 17, 17), (1, 192)):
            with self.assertRaises(ValueError):
                _decode(bytes(tiles)+buf.getvalue(), baseline)
        refreshed = _decode(bytes([253])+self.image[1:], changed)
        self.assertEqual(refreshed.tobytes(), baseline.tobytes())
