"""Authenticated two-lane DXGI stream and UI Automation backend for Controller.fast."""
import base64
from collections import deque
import io
import queue
import socket
import threading
import time
import uuid
from pathlib import Path

from .application_policy import check_app
from .fast import Frame

GUEST = Path(__file__).with_name("scripts") / "NativeDesktop.cs"
ROLES = {50019: "TabItem", 50002: "CheckBox", 50024: "TreeItem"}


def _decode(payload, canvas):
    from PIL import Image
    count = payload[0]
    if count == 253:
        count = 0
    tiles = payload[1:1+count]
    if count and (canvas is None or len(set(tiles)) != count or max(tiles) >= 192):
        raise ValueError("Invalid tile baseline or index")
    size = (1024, 64*((count+15)//16) if count else 768)
    with Image.open(io.BytesIO(payload[1+count:]), formats=["JPEG"]) as encoded:
        if encoded.size != size:
            raise ValueError("Unexpected DXGI frame geometry")
        region = encoded.convert("RGB")
    if not count:
        return region
    image = canvas.copy()
    for i, tile in enumerate(tiles):
        x, y = i%16*64, i//16*64
        image.paste(region.crop((x, y, x+64, y+64)), (tile%16*64, tile//16*64))
    return image


def _event(payload):
    pid, hwnd, token, kind, type_id, label, value = payload[1:].decode().split("|")
    return dict(pid=int(pid), window_id=int(hwnd), command=int(token), kind=int(kind),
                type_id=int(type_id), label=base64.b64decode(label, validate=True).decode(),
                value=value)


class NativeSource:
    """Attach to one foreground window. The Worker is the only click caller."""
    @classmethod
    def accept(cls, vm_id, service, generation, key, *, launch, target=None):
        from hv_duplex import wire
        if len(key) != 32 or not isinstance(generation, uuid.UUID):
            raise ValueError("Fresh UUID and one-use 32-byte secret required")
        sockets = []
        try:
            with wire.listener(str(vm_id), str(service)) as listener:
                launch()
                for lane in range(2):
                    channel, peer = listener.accept()
                    sockets.append(channel)
                    channel.settimeout(7)
                    wire.check_peer(vm_id, peer[0])
                    wire.authenticate(channel, key, generation, lane)
            return cls(vm_id, generation, *sockets, target=target)
        except BaseException:
            for channel in sockets:
                channel.close()
            raise

    def __init__(self, vm_id, generation, control, data, *, target=None):
        from hv_duplex import wire
        self.vm_id, self.generation = vm_id, generation
        self._wire, self._control, self._data = wire, control, data
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._reports = queue.Queue(4)
        self._frames = queue.Queue(1)
        self.events = deque(maxlen=256)
        self.samples = deque(maxlen=512)
        self.acks = queue.Queue(32)
        self._number = self._seq = 0
        self._pending = self.error = None
        self.target = target
        self._elements = {}
        # Request start precedes the guest timestamp. Use a conservative lower bound.
        samples = [self._command(wire.PING) for _ in range(4)]
        # Windows monotonic() can advance in ~16 ms increments. Deduct one tick.
        self._offset = max(a["start"]-a["guest_in"]/1e6 for a in samples) - .020
        self._reader = threading.Thread(target=self._pump, daemon=True, name="dxgi-rx")
        self._reader.start()
        try:
            self.initial = self.observe()
            self._keep = threading.Thread(target=self._heartbeat, daemon=True, name="dxgi-ping")
            self._keep.start()
        except BaseException:
            self.close()
            raise

    def _command(self, op, prior=0, index=0):
        with self._lock:
            if self._stop.is_set() and op != self._wire.QUIT:
                raise RuntimeError(self.error or "Stream stopped")
            self._seq += 1
            start = time.monotonic()
            submitted = time.perf_counter_ns()
            self._control.sendall(self._wire.pack(op, self._seq, prior, index))
            kind, seq, flags, arrived, sent, payload = self._wire.receive(self._control)
            if kind != self._wire.ACK or seq != self._seq or payload:
                raise ValueError("Invalid control ACK")
            return dict(command=seq, flags=flags, guest_in=arrived, guest_out=sent,
                        start=start, submitted_ns=submitted, ack_ns=time.perf_counter_ns())

    def _heartbeat(self):
        try:
            while not self._stop.wait(2):
                self._command(self._wire.PING)
        except Exception as exc:
            self._fail(exc)

    def _fail(self, exc):
        if not self._stop.is_set():
            self.error = str(exc)
            self._stop.set()
            for q in (self._reports, self._frames):
                try:
                    q.put_nowait(exc)
                except queue.Full:
                    pass

    def _pump(self):
        order = self._wire.Sequence(self.generation)
        canvas = None
        number = 0
        try:
            while not self._stop.is_set():
                kind, seq, command, stamp, sent, data = self._wire.receive(self._data)
                arrived = time.perf_counter()
                order.next(self.generation, seq)
                if kind != self._wire.DATA or not data:
                    raise ValueError("Guest feed failed")
                if command:
                    self._reports.put_nowait((command, data, arrived))
                elif data[0] == 254:
                    self.events.append(dict(**_event(data), guest_us=stamp, received=arrived))
                elif data[0] != 255:
                    canvas = _decode(data, canvas)
                    number += 1
                    self.samples.append(dict(frame=number, packet=seq, mode="refresh" if data[0]==253
                                             else "delta" if data[0] else "full", start_us=stamp,
                                             sent_us=sent, received=arrived, ready=time.perf_counter()))
                    # Apply every delta, expose only the newest reconstructed image.
                    try:
                        self._frames.get_nowait()
                    except queue.Empty:
                        pass
                    self._frames.put_nowait((stamp/1e6+self._offset, canvas, stamp))
        except Exception as exc:
            self._fail(exc)

    def read(self):
        if self._stop.is_set():
            raise EOFError(self.error or "Native source closed")
        item = self._frames.get(timeout=4)
        if isinstance(item, Exception):
            raise item
        self._number += 1
        return Frame(self._number, item[0], *self.target, item[1], item[2])

    def _report(self, command):
        reply = self._reports.get(timeout=4)
        if isinstance(reply, Exception):
            raise reply
        token, body, received = reply
        if token != command:
            raise ValueError("Unpaired guest readback")
        if body.startswith(b"ERR "):
            raise ValueError(body.decode()[:200])
        signal, header, *rows = body.decode().splitlines()
        pid, hwnd, exe, errors = header.split("|")
        target = int(pid), int(hwnd)
        if self.target is None:
            self.target = target
        if target != self.target:
            raise ValueError("Wrong guest window")
        app = check_app(base64.b64decode(exe, validate=True).decode())
        elements = {}
        for index, row in enumerate(rows):
            kind, x, y, w, h, value, label = row.split("|")
            token = f"{self.generation.hex}:{command}:{index}"
            elements[token] = dict(element_token=token, role=ROLES[int(kind)], type_id=int(kind),
                                   label=base64.b64decode(label, validate=True).decode(), value=value,
                                   frame=dict(x=int(x), y=int(y), w=int(w), h=int(h)))
        self._elements, self._app = elements, app
        return dict(pid=target[0], window_id=target[1], app_name=app, elements=list(elements.values()),
                    elements_complete=True, truncated=False, scope="visible tabs, checkboxes and tree items",
                    signal=signal, command=command, received=received, callback_errors=int(errors))

    def observe(self, parent=None):
        if parent is None:
            if self._pending:
                raise ValueError("Outstanding verification")
            return self._report(self._command(9)["command"])
        if not self._pending or self._pending[0] != parent:
            raise ValueError("Wrong parent action")
        _, ack, element = self._pending
        result = self._report(ack["command"])
        self._pending = None
        result["parent_action_id"] = parent
        result["event"] = next((e for e in reversed(self.events.copy())
            if (e["pid"], e["window_id"]) == self.target and e["command"] == ack["command"]
            and e["label"] == element["label"] and e["type_id"] == element["type_id"]
            and ack["guest_in"] <= e["guest_us"] <= ack["guest_in"]+300000
            and e["received"] <= result["received"]), None)
        return result

    def pointer_probe(self, args, source):
        element = self._elements.get(args["element_token"])
        confirmed = bool(element and (args["pid"], args["window_id"]) == self.target
                         and element["frame"] == source["expected_element"]["frame"]
                         and element["label"] == source["expected_label"]
                         and not self._stop.is_set() and not self._pending)
        return {"confirmed": confirmed, "guard": "snapshot binding + guest ElementFromPoint at injection"}

    def dispatch(self, action_id, args):
        try:
            check_app(self._app)
        except (OSError, ValueError) as exc:
            return dict(effect="refused", dispatched=False, error=str(exc))
        element = self._elements.pop(args["element_token"])
        _, prior, index = element["element_token"].split(":")
        ack = self._command(9, int(prior), int(index))
        ack["validation_capture_us"] = self.validation_capture_us
        if ack["flags"] != self.target[0]:
            try:
                self._report(ack["command"])
            except ValueError as exc:
                if ack["flags"] == 0:
                    return dict(effect="refused", dispatched=False, error=str(exc), ack=ack)
            return dict(effect="unknown", ack=ack, no_retry=True)
        self._pending = action_id, ack, element
        message = dict(action_id=action_id, **ack)
        if self.acks.full():
            try:
                self.acks.get_nowait()
            except queue.Empty:
                pass
        self.acks.put_nowait(message)
        return dict(effect="unverifiable", dispatched=True, ack=ack, verification="pending")

    def close(self):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self._stop.set()
        try:
            self._command(self._wire.QUIT)
        except (OSError, ValueError, EOFError):
            pass
        finally:
            for sock in (self._control, self._data):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            try:
                self._frames.put_nowait(EOFError("Closed"))
            except queue.Full:
                pass
            for t in (self._reader, getattr(self, "_keep", None)):
                if t:
                    t.join(2)
