import threading

from aceclient.writer import Writer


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
