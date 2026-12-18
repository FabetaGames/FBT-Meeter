import sys

from fbtmeeter import realtime


def test_boost_process_is_safe_and_shortens_gil_interval():
    old = sys.getswitchinterval()
    try:
        realtime._done = False
        applied = realtime.boost_process()
        assert "GIL 1 ms" in applied
        assert sys.getswitchinterval() <= 0.001
        assert realtime.boost_process() == []      # só uma vez
    finally:
        sys.setswitchinterval(old)


def test_boost_thread_is_noop_off_windows_and_once_per_thread():
    assert realtime.boost_thread() in (True, False)
    assert realtime.boost_thread() is True          # já marcado nesta thread


def test_ring_reader_learns_when_shrinking_the_buffer_was_too_much():
    import numpy as np
    from fbtmeeter.ring import FrameRing
    ring = FrameRing(48000)
    rd = ring.reader(block=128, min_target=192, decay_frames=1000)
    rd.target = 704
    rd._primed, rd._cursor = True, float(ring._wpos)
    ring.write(np.zeros((4000, 2), np.float32))
    rd._cursor = float(ring._wpos - rd.target)
    rd._stable = 1000
    rd.read(128)                       # encolhe um passo
    assert rd.target < 704 and rd._pre_decay == 704
    shrunk = rd.target
    rd._cursor = float(ring._wpos)     # falta áudio logo em seguida: underrun
    rd.read(128)
    assert rd._safe == 704             # aprendeu: não volta a descer abaixo disso
    rd._stable = 10_000
    rd.target = 704
    rd.read(128)
    assert rd.target >= 704 or shrunk >= 704
