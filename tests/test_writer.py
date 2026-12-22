import threading

from aceclient.writer import Writer, keep, state


def test_writes_are_done_in_order_in_a_thread_of_their_own():
    w, done = Writer("test", 10), []
    for i in range(5):
        assert w.put(lambda i=i: done.append((i, threading.current_thread().name)))
    w.join()
    assert done == [(i, "test") for i in range(5)]


def test_more_than_the_limit_waiting_is_refused_closing_never_is():
    w, go = Writer("test", 10), threading.Event()
    assert w.put(lambda: go.wait(5), 6)  # the disk, busy
    assert not w.put(lambda: None, 5)  # 11 would wait
    assert w.put(lambda: None, 4)
    assert w.put(lambda: None, 0)  # closing a file, say: always
    go.set()
    w.join()
    assert w.waiting == 0 and w.put(lambda: None, 10)


def test_a_bug_in_a_write_doesnt_stop_the_ones_after_it(caplog):
    w, done = Writer("test", 10), []
    w.put(lambda: 1 / 0)
    w.put(lambda: done.append(1))
    w.join()
    assert done == [1] and "a write failed" in caplog.text


def test_a_state_file_is_kept_by_the_state_thread(tmp_path, caplog):
    keep(str(tmp_path / "x.json"), b"{}", "x")
    keep(str(tmp_path / "x.json" / "under a file"), b"{}", "y")  # can't be
    state.join()
    assert (tmp_path / "x.json").read_bytes() == b"{}"
    assert "can't keep y" in caplog.text


def test_what_waits_is_written_when_aceclient_stops_but_never_hangs_it():
    w, go, done = Writer("test", 10), threading.Event(), []
    w.flush(1)  # nothing written yet: no thread, nothing to wait for
    w.put(lambda: (go.wait(5), done.append(1)))
    w.flush(0.1)  # a disk that doesn't answer: given up on
    assert done == []
    go.set()
    w.flush(5)
    assert done == [1]


def test_idle_runs_once_caught_up_and_before_a_flush_is_done():
    idle, done = [], []
    w = Writer("test", 10, lambda: idle.append(len(done)))
    go = threading.Event()
    w.put(lambda: go.wait(5))
    for i in range(3):
        w.put(lambda i=i: done.append(i))
    go.set()
    w.flush(5)
    assert done == [0, 1, 2] and idle and idle[0] == 3  # after the lot, not each


def test_idle_runs_once_in_a_while_not_each_time_nothing_waits(monkeypatch):
    from aceclient import writer

    monkeypatch.setattr(writer, "IDLE_EVERY", 0.3)
    ran, left = [], [True, False]
    done = threading.Event()

    def idle():
        ran.append(1)
        if left and left.pop(0):  # not done: run again with no new job
            return True
        done.set()
        return False

    w = Writer("test", 10, idle)
    for _ in range(5):
        w.put(lambda: None)
        w.queue.join()  # caught up each time
    assert ran == []
    assert done.wait(5) and ran == [1, 1]


def test_idle_runs_while_always_busy_too(monkeypatch):
    from aceclient import writer

    monkeypatch.setattr(writer, "IDLE_EVERY", 0.0)
    idle = []
    w, go = Writer("test", 10, lambda: idle.append(1)), threading.Event()
    w.put(lambda: go.wait(5))
    w.put(lambda: None)
    w.put(lambda: None)
    go.set()
    w.queue.join()
    assert len(idle) == 3
