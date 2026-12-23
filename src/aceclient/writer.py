"""A thread that writes to disk for the event loop, in the order asked: a slow
disk (a folder shared into a VM over 9p, say) never holds up the video. Used by
[collect], by recordings (log.record), and for the small state files (keep())."""

import atexit
import logging
import queue
import threading
import time
import weakref

from .config import write_atomic

log = logging.getLogger("ace")
FLUSH_AT_EXIT = 5.0  # seconds each writer gets to finish when aceclient stops
IDLE_EVERY = 1.0  # seconds from one idle() to the next


class Writer:
    def __init__(self, name, limit, idle=None):
        self.name = name  # the thread's
        self.limit = limit  # what may wait at most, in the units put() is told
        # run in the thread every IDLE_EVERY s while there are jobs: what they
        # left in memory (a file's buffer, a transaction) goes to disk then, in
        # one go. Many small writes to a disk over the network (9p) cost a round
        # trip each: with one every time nothing was waiting, a recording made
        # over 100 a second. True if something is left to do: run again
        self.idle = idle
        self.idled_at = time.monotonic()
        self.waiting = 0
        self.lock = threading.Lock()
        self.queue = queue.Queue()
        self.thread = None  # started with the first write
        ref = weakref.ref(self)
        atexit.register(lambda: (w := ref()) and w.flush(FLUSH_AT_EXIT))

    def put(self, job, size=1):
        """job() run in the thread, after what was put before it; False, and not
        run, if more than the limit would be waiting. Size 0 always goes (closing
        files, say: it must happen whatever is waiting)."""
        with self.lock:
            if size and self.waiting + size > self.limit:
                return False
            self.waiting += size
            if self.thread is None:
                self.thread = threading.Thread(
                    target=self.run, name=self.name, daemon=True
                )
                self.thread.start()
            # enqueue inside the lock so concurrent callers preserve submission order
            self.queue.put((job, size))
        return True

    def run(self):
        due = False  # whether idle() has something to put on disk
        while True:
            wait = self.idled_at + IDLE_EVERY - time.monotonic() if due else None
            try:
                job, size = self.queue.get(timeout=wait and max(0, wait))
            except queue.Empty:
                due = self.run_idle()
                continue
            try:
                job()
            except Exception:  # a bug in a job: said, and the next ones still run
                log.exception("%s: a write failed", self.name)
            finally:
                due = self.idle is not None
                if due and time.monotonic() - self.idled_at >= IDLE_EVERY:
                    due = self.run_idle()
                with self.lock:
                    self.waiting -= size
                self.queue.task_done()

    def run_idle(self):
        try:
            return bool(self.idle())
        except Exception:
            log.exception("%s: a write failed", self.name)
            return False
        finally:  # from its end: a slow one leaves time for the jobs waiting
            self.idled_at = time.monotonic()

    def flush(self, timeout):
        """Wait, up to timeout seconds (None: as long as it takes), for what was
        put so far to be written."""
        if self.thread is not None:
            done = threading.Event()

            def last():  # done once what the jobs left in memory is on disk too
                if self.idle:
                    self.idle()
                done.set()

            self.put(last, 0)
            done.wait(timeout)

    def join(self):
        """Wait until everything put so far is on disk (tests, mostly)."""
        self.flush(None)
        self.queue.join()


# the small state files (peers.json, paces.json, stats.json, unknown.json, the id
# cache): each write is the whole file, so with too many waiting, one left out is
# made up by the next
state = Writer("state", 100)


def keep(path, data, what):
    """write_atomic(path, data) by the state thread; failing is a warning. data may
    be a function returning the bytes, run in the thread too: for a file that takes
    long to put together. False if too many writes are waiting: this one is not made."""

    def job():
        try:
            write_atomic(path, data() if callable(data) else data)
        except OSError as e:
            log.warning("can't keep %s in %s: %r", what, path, e)

    return state.put(job)
