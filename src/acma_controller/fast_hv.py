"""Optional read-only Hyper-V display lane. No guest input commands."""
import io
import socket
import struct
import threading
import time

from .fast import Frame

# Absolute display dimensions and changed rectangle. An empty rectangle
# confirms that a fresh guest capture was byte-identical to its predecessor.
WINDOW = struct.Struct("<IQ6H")
VERSION = 0x46415301


class HyperVSource:
    def __init__(self, vm_id, channel, *, fps=12):
        if not 1 <= fps <= 30:
            raise ValueError("Expected 1..30 frames per second")
        self.vm_id = vm_id
        self.channel = channel
        self.period = 1 / fps
        self.next_request = self.seq = 0
        self.stop = threading.Event()
        self.canvas = self.target = None

    @classmethod
    def accept(cls, vm_id, service, generation, key, *, fps=12):
        """Use a fresh UUID and 32 random bytes for each connection."""
        from hv_duplex import wire
        if len(key) != 32:
            raise ValueError("One-use 32-byte key required")
        with wire.listener(str(vm_id), str(service)) as listener:
            channel, addr = listener.accept()
        try:
            channel.settimeout(5)
            wire.check_peer(vm_id, addr[0])
            wire.authenticate(channel, key, generation, 1)
            return cls(vm_id, channel, fps=fps)
        except BaseException:
            channel.close()
            raise

    def read(self):
        from hv_duplex import wire
        from PIL import Image
        if self.stop.wait(max(0, self.next_request-time.monotonic())):
            raise EOFError("Closed")
        self.seq += 1
        start = time.monotonic()
        self.next_request = start + self.period
        self.channel.sendall(wire.pack(wire.START, self.seq, VERSION))
        kind, seq, version, _, _, data = wire.receive(self.channel)
        if (kind, seq, version) != (wire.DATA, self.seq, VERSION):
            raise ValueError("Unexpected capture reply")
        pid, hwnd, width, height, x, y, w, h = WINDOW.unpack_from(data)
        if not pid or not hwnd or not 0 < width*height <= 16_777_216:
            raise ValueError("Invalid display or focus")
        target = pid, hwnd, width, height
        full = (x, y, w, h) == (0, 0, width, height)
        if not full and (self.canvas is None or target != self.target):
            raise ValueError("Missing display baseline")
        payload = data[WINDOW.size:]
        if w and h and x+w <= width and y+h <= height:
            with Image.open(io.BytesIO(payload), formats=["JPEG"]) as im:
                if im.size != (w, h):
                    raise ValueError("Invalid region dimensions")
                if full:
                    self.canvas = im.convert("RGB")
                    self.target = target
                else:
                    self.canvas.paste(im.convert("RGB"), (x, y))
        elif x or y or w or h or payload:
            raise ValueError("Invalid delta")
        return Frame(seq, start, pid, hwnd, self.canvas.copy())

    def close(self):
        self.stop.set()
        try:
            self.channel.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.channel.close()


def serve(channel, capture):
    """Respond only to ordered capture requests on the authenticated guest lane."""
    from hv_duplex import wire
    from PIL import ImageChops
    seq = 0
    previous = identity = None
    while True:
        kind, index, version, _, _, data = wire.receive(channel)
        if (kind, index, version) != (wire.START, seq+1, VERSION) or data:
            raise ValueError("Invalid capture request")
        seq = index
        pid, hwnd, image = capture()
        image = image.convert("RGB")
        target = pid, hwnd, image.size
        if target != identity or seq % 45 == 0:
            region = (0, 0, *image.size)
        else:
            region = ImageChops.difference(image, previous).getbbox()
        buf = io.BytesIO()
        x = y = w = h = 0
        if region:
            # Align JPEG blocks so unrelated changes do not perturb a patch.
            left, top, right, bottom = region
            x, y = left // 16 * 16, top // 16 * 16
            part = image.crop((x, y, min(image.width, (right+15)//16*16),
                               min(image.height, (bottom+15)//16*16)))
            w, h = part.size
            part.save(buf, "JPEG", quality=90)
        header = WINDOW.pack(pid, hwnd, *image.size, x, y, w, h)
        channel.sendall(wire.pack(wire.DATA, seq, VERSION, payload=header+buf.getvalue()))
        previous, identity = image, target


def guest(service, generation, key):
    """Run in a dedicated interactive Python 3.12+ process inside the guest."""
    import ctypes as ct
    import hmac
    from PIL import ImageGrab
    from hv_duplex import wire

    user = ct.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = ct.c_void_p
    user.GetWindowThreadProcessId.argtypes = [ct.c_void_p, ct.POINTER(ct.c_ulong)]
    if not user.SetProcessDPIAware() or user.GetSystemMetrics(80) != 1:
        raise RuntimeError("Requires a DPI-aware single-display guest")

    def identity():
        hwnd = user.GetForegroundWindow()
        pid = ct.c_ulong()
        if not hwnd or not user.GetWindowThreadProcessId(hwnd, ct.byref(pid)):
            raise RuntimeError("No foreground window")
        return pid.value, hwnd

    def capture():
        target = identity()
        image = ImageGrab.grab()
        if identity() != target:
            raise RuntimeError("Focus changed during capture")
        return *target, image

    with socket.socket(socket.AF_HYPERV, socket.SOCK_STREAM, socket.HV_PROTOCOL_RAW) as channel:
        channel.settimeout(5)
        channel.connect((socket.HV_GUID_PARENT, str(service)))
        challenge = bytes(wire.readn(channel, 49))
        if len(key) != 32 or challenge[:17] != generation.bytes+b"\x01":
            raise PermissionError("Wrong stream")
        channel.sendall(hmac.digest(key, b"G"+challenge, "sha256"))
        if not hmac.compare_digest(wire.readn(channel, 32), hmac.digest(key, b"H"+challenge, "sha256")):
            raise PermissionError("Wrong host")
        try:
            serve(channel, capture)
        except EOFError:
            return
