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
IDLE_EVERY = 1.0  # seconds a busy writer goes on at most before idle() is run


class Writer:
    def __init__(self, name, limit, idle=None):
        self.name = name  # the thread's
        self.limit = limit  # what may wait at most, in the units put() is told
        # run in the thread once nothing is waiting, and at least every
        # IDLE_EVERY s while there always is: what the jobs left in memory
        # (a file's buffer, a transaction) goes to disk then, in one go. Many
        # small writes to a disk over the network (9p) cost a round trip each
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
        while True:
            job, size = self.queue.get()
            try:
                job()
                now = time.monotonic()
                if self.idle and (
                    self.queue.empty() or now - self.idled_at > IDLE_EVERY
                ):
                    self.idled_at = now
                    self.idle()
            except Exception:  # a bug in a job: said, and the next ones still run
                log.exception("%s: a write failed", self.name)
            finally:
                with self.lock:
                    self.waiting -= size
                self.queue.task_done()

    def flush(self, timeout):
        """Wait, up to timeout seconds, for what was put so far to be written."""
        if self.thread is not None:
            done = threading.Event()

            def last():  # done once what the jobs left in memory is on disk too
                if self.idle:
                    self.idle()
                done.set()

            self.put(last, 0)
            done.wait(timeout)

    def join(self):
        """Wait until everything put so far is written (tests, mostly)."""
        self.queue.join()


# the small state files (peers.json, paces.json, unknown.json, the id cache): each write is
# the whole file, so with too many waiting, one left out is made up by the next
state = Writer("state", 100)


def keep(path, data, what):
    """write_atomic(path, data) by the state thread; failing is a warning."""

    def job():
        try:
            write_atomic(path, data)
        except OSError as e:
            log.warning("can't keep %s in %s: %r", what, path, e)

    state.put(job)
