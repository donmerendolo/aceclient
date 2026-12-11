"""A thread that writes to disk for the event loop, in the order asked: a slow
disk (a folder shared into a VM over 9p, say) never holds up the video. Used by
[collect] and by recordings (log.record)."""

import logging
import queue
import threading

log = logging.getLogger("ace")


class Writer:
    def __init__(self, name, limit):
        self.name = name  # the thread's
        self.limit = limit  # what may wait at most, in the units put() is told
        self.waiting = 0
        self.lock = threading.Lock()
        self.queue = queue.Queue()
        self.thread = None  # started with the first write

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
        self.queue.put((job, size))
        return True

    def run(self):
        while True:
            job, size = self.queue.get()
            try:
                job()
            except Exception:  # a bug in a job: said, and the next ones still run
                log.exception("%s: a write failed", self.name)
            finally:
                with self.lock:
                    self.waiting -= size
                self.queue.task_done()

    def join(self):
        """Wait until everything put so far is written (tests, mostly)."""
        self.queue.join()
