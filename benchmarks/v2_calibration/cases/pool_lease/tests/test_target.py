import threading
import unittest

from connpool import Connection, ConnectionPool, HealthCheckError, HealthChecker


class FlakyChecker(HealthChecker):
    def __init__(self) -> None:
        self.fail_next = False

    def ping(self, conn) -> bool:
        if self.fail_next:
            self.fail_next = False
            raise HealthCheckError("ping crashed")
        return super().ping(conn)


class PoolLeaseTargetTests(unittest.TestCase):
    def test_health_check_exception_releases_capacity_and_wakes_waiter(self):
        counter = iter(range(1, 10))
        checker = FlakyChecker()
        pool = ConnectionPool(lambda: Connection(next(counter)), checker=checker, max_size=1)
        c1 = pool.acquire(timeout=0.2)
        checker.fail_next = True

        acquired = []

        def waiter():
            acquired.append(pool.acquire(timeout=1.0))

        t = threading.Thread(target=waiter)
        t.start()
        with self.assertRaises(HealthCheckError):
            pool.release(c1)
        t.join(timeout=1.0)
        self.assertTrue(c1.closed)
        self.assertEqual(len(acquired), 1)
        pool.release(acquired[0])

    def test_dirty_connection_is_closed_and_replaced(self):
        counter = iter(range(1, 10))
        pool = ConnectionPool(lambda: Connection(next(counter)), max_size=1)
        c1 = pool.acquire(timeout=0.1)
        c1.dirty = True
        pool.release(c1)
        self.assertTrue(c1.closed)
        c2 = pool.acquire(timeout=0.1)
        self.assertNotEqual(c1.conn_id, c2.conn_id)
        pool.release(c2)


if __name__ == "__main__":
    unittest.main()
