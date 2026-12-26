"""One live observation stream, one current goal, one existing input worker."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import threading
import time
import uuid


@dataclass(frozen=True)
class Frame:
    sequence: int
    captured: float  # conservative lower bound, host monotonic seconds
    pid: int
    window_id: int
    image: object  # full primary display, physical pixels


def fingerprint(image, point):
    x, y = point
    if not (0 <= x < image.width and 0 <= y < image.height):
        raise ValueError("Point outside display")
    return sha256(image.crop((x-22, y-12, x+22, y+12)).tobytes()).hexdigest()


class FastSession:
    """Source.read() must block until a new frame. Model receives a private copy."""
    def __init__(self, controller, source, model, *, max_age=.5, execute=False, vision=None):
        if not 0 < max_age <= 2 or type(execute) is not bool:
            raise ValueError("Invalid freshness or execution setting")
        if str(source.vm_id).lower() != str(controller.config.vm_id).lower():
            raise ValueError("Wrong VM")
        self.controller, self.source, self.model = controller, source, model
        self.max_age, self.execute = max_age, execute
        self.generation = uuid.uuid4().hex
        self.condition = threading.Condition()
        self.latest = self.error = self.ticket = None
        self.cached = {}
        self.vision = vision
        self.after = 0
        self.closed = self.busy = self.disposed = False
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="acma-fast")
        self.reader = threading.Thread(target=self._receive, daemon=True, name="acma-frames")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def invalidate(self):
        with self.condition:
            self.closed = True
            self.latest = self.ticket = None
            self.cached.clear()
            self.condition.notify_all()

    def close(self):
        self.invalidate()
        with self.condition:
            if self.disposed:
                return
            self.disposed = True
        self.source.close()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.reader.join(timeout=2)
        if self.reader.is_alive():
            raise RuntimeError("Frame source failed to stop")

    def _receive(self):
        last = 0
        stamp = -1
        try:
            while not self.closed:
                f = self.source.read()
                if (f.sequence != last+1 or not stamp <= f.captured <= time.monotonic()
                        or f.image.mode != "RGB"):
                    raise ValueError("Invalid frame order, time or format")
                last, stamp = f.sequence, f.captured
                with self.condition:
                    if self.closed:
                        return
                    old = self.latest
                    if old and (old.pid, old.window_id, old.image.size) != (f.pid, f.window_id, f.image.size):
                        self.cached.clear()
                        if self.busy:
                            raise ValueError("Foreground or display changed during a goal")
                    self.latest = Frame(last, stamp, f.pid, f.window_id, f.image.copy())
                    self.condition.notify_all()
        except Exception as exc:
            self.error = str(exc)
            self.invalidate()

    def _check(self, deadline):
        c = self.controller
        if (self.closed or not c.started or c.stopping.is_set()
                or c.store.mode() != "running" or time.monotonic() >= deadline):
            raise ValueError(self.error or "Session expired or admission closed")

    def _frame(self, target, deadline, after=0):
        with self.condition:
            while True:
                self._check(deadline)
                f = self.latest
                if f and f.captured >= after:
                    if (f.pid, f.window_id) != target:
                        raise ValueError("Foreground changed")
                    if time.monotonic()-f.captured > self.max_age:
                        raise ValueError("Stale frame")
                    return f
                self.condition.wait(min(.05, max(0, deadline-time.monotonic())))

    def submit(self, *, pid, window_id, label, goal, seconds=15):
        if (not 0 < seconds <= 120 or not all(type(x) is int and x > 0 for x in (pid, window_id))
                or not all(isinstance(x, str) and x.strip() for x in (label, goal))):
            raise ValueError("Expected bounded goal and explicit window and label")
        deadline = time.monotonic()+seconds
        with self.condition:
            self._check(deadline)
            if self.busy:
                raise ValueError("One current goal per stream")
            self.busy = True
            future = self.pool.submit(self._guarded_run, (pid, window_id), label, goal, deadline)
            future.add_done_callback(self._cancelled)
            return future

    def _cancelled(self, future):
        if future.cancelled():
            with self.condition:
                self.busy = False

    def _guarded_run(self, target, label, goal, deadline):
        try:
            return self._run(target, label, goal, deadline)
        finally:
            with self.condition:
                self.busy = False

    def _run(self, target, label, goal, deadline):
        c = self.controller
        task = "fast-"+uuid.uuid4().hex
        window = dict(pid=target[0], window_id=target[1])
        frame = self._frame(target, deadline, self.after)
        key = (target, label, goal, frame.image.size)
        cache = self.cached.get(key)
        features = self.vision(frame.image) if self.vision else None
        hit = bool(cache and (not self.vision or self.vision.matches(features, cache[0])) and
                   fingerprint(frame.image, cache[1]) == cache[2])
        point = cache[1] if hit else tuple(self.model(frame.image.copy(), goal))
        if len(point) != 2 or not all(type(x) is int for x in point):
            raise ValueError("Expected one integer pixel pair")
        digest = fingerprint(frame.image, point)

        def observe():
            self._check(deadline)
            spec = dict(vm_id=c.config.vm_id, kind="observe", tool="get_window_state",
                        arguments=dict(**window, tree_format="elements", include_screenshot=False))
            return c.wait(c.submit(spec, task), max(0, deadline-time.monotonic()))

        with c.lock:
            if c.unresolved() or c.vm.pending():
                raise ValueError("Resolve outstanding actions before fast dispatch")
            before = observe()
            state = before.get("result") or {}
            if (before["state"] != "succeeded" or state.get("truncated")
                    or state.get("elements_complete") is not True
                    or (state.get("pid"), state.get("window_id")) != target):
                raise ValueError("No complete matching window observation")
            matches = [e for e in state.get("elements", []) if e.get("label") == label]
            if len(matches) != 1 or not matches[0].get("element_token"):
                raise ValueError("Expected one named actionable element")
            element = matches[0]
            rect = element["frame"]
            for v, axis, size in zip(point, "xy", "wh"):
                if not rect[axis] <= v < rect[axis]+rect[size]:
                    raise ValueError("Model missed observed element")
            fresh = self._frame(target, deadline, frame.captured)
            if fresh.image.size != frame.image.size or fingerprint(fresh.image, point) != digest:
                raise ValueError("Target changed during inference")
            with self.condition:
                self._check(deadline)
                if key not in self.cached and len(self.cached) >= 16:
                    del self.cached[next(iter(self.cached))]
                self.cached[key] = features, point, digest
            info = dict(generation=self.generation, task=task, source=before["id"],
                        sequence=frame.sequence, checked=fresh.sequence, point=list(point),
                        cache_hit=hit, label=label)
            if not self.execute:
                return dict(candidate=info, dispatched=False)
            args = dict(**window, element_token=element["element_token"], delivery_mode="foreground")
            spec = dict(vm_id=c.config.vm_id, kind="desktop", tool="click",
                        arguments=args, fast=info)
            with self.condition:
                self._check(deadline)
                self.ticket = (info, target, deadline, digest, frame.image.size)
            try:
                identifier = c.submit(spec, task)
                row = c.wait(identifier, max(0, deadline-time.monotonic()))
            finally:
                with self.condition:
                    self.ticket = None
            self.after = time.monotonic()
            result = dict(candidate=info, action=row, retry_action=False)
            c.references.clear()
            if row.get("wait_expired") or row["state"] == "unknown":
                self.invalidate()
                return result
            if row["state"] in ("succeeded", "unverified"):
                try:
                    readback = result["readback"] = observe()
                    observed = readback.get("result") or {}
                    if (readback["state"] != "succeeded"
                            or (observed.get("pid"), observed.get("window_id")) != target):
                        self.invalidate()
                        result["readback_error"] = "Missing or foreign observation"
                except Exception as exc:
                    self.invalidate()
                    result["readback_error"] = str(exc)
            return result

    def authorize(self, info, pointer, source):
        # Called by Worker only, after the normal hit test and window queries.
        with self.condition:
            ticket, self.ticket = self.ticket, None
            if not ticket or ticket[0] != info or not pointer or not pointer.get("confirmed"):
                return False
            if source.get("source_action") != info["source"] or source.get("expected_label") != info["label"]:
                return False
            _, target, deadline, digest, size = ticket
            try:
                f = self._frame(target, deadline)
                return f.image.size == size and fingerprint(f.image, info["point"]) == digest
            except ValueError:
                return False
