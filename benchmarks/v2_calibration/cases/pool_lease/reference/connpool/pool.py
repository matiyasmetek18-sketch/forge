from contextlib import contextmanager
import threading

from .health import HealthChecker


class PoolExhaustedError(TimeoutError):
    pass


class PoolClosedError(RuntimeError):
    pass


class ConnectionPool:
    def __init__(self, factory, checker: HealthChecker | None = None, max_size: int = 2) -> None:
        if max_size < 1:
            raise ValueError("max_size must be positive")
        self._factory = factory
        self._checker = checker or HealthChecker()
        self._max_size = max_size
        self._idle = []
        self._active = 0
        self._closed = False
        self._cond = threading.Condition()

    def acquire(self, timeout: float | None = 1.0):
        with self._cond:
            if self._closed:
                raise PoolClosedError("pool is closed")
            while not self._idle and self._active >= self._max_size:
                if not self._cond.wait(timeout=timeout):
                    raise PoolExhaustedError("timed out waiting for connection")
                if self._closed:
                    raise PoolClosedError("pool is closed")
            if self._idle:
                conn = self._idle.pop()
            else:
                conn = self._factory()
            self._active += 1
            return conn

    def release(self, conn) -> None:
        healthy = False
        try:
            if not conn.dirty and not conn.closed:
                healthy = bool(self._checker.ping(conn))
        finally:
            with self._cond:
                self._active = max(0, self._active - 1)
                if self._closed or not healthy:
                    conn.close()
                else:
                    self._idle.append(conn)
                self._cond.notify()

    @contextmanager
    def lease(self, timeout: float | None = 1.0):
        conn = self.acquire(timeout=timeout)
        try:
            yield conn
        finally:
            self.release(conn)

    def close_all(self) -> None:
        with self._cond:
            self._closed = True
            while self._idle:
                self._idle.pop().close()
            self._cond.notify_all()
