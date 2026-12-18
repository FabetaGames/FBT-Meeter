import sys

from fbtmeeter import realtime


def test_boost_process_is_safe_and_shortens_gil_interval():
    old = sys.getswitchinterval()
    try:
        realtime._done = False
        applied = realtime.boost_process()
        assert "GIL 0,5 ms" in applied
        assert sys.getswitchinterval() <= 0.001
        assert realtime.boost_process() == []      # só uma vez
    finally:
        sys.setswitchinterval(old)


def test_boost_thread_is_noop_off_windows_and_once_per_thread():
    assert realtime.boost_thread() in (True, False)
    assert realtime.boost_thread() is True          # já marcado nesta thread
