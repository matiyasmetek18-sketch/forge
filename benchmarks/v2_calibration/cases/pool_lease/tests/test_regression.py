import unittest

from connpool import Connection, ConnectionPool, PoolClosedError, PoolExhaustedError


class PoolLeaseRegressionTests(unittest.TestCase):
    def test_reuse_exhaustion_and_close(self):
        counter = iter(range(1, 10))
        pool = ConnectionPool(lambda: Connection(next(counter)), max_size=1)
        with pool.lease(timeout=0.1) as c1:
            with self.assertRaises(PoolExhaustedError):
                pool.acquire(timeout=0.02)
        c2 = pool.acquire(timeout=0.1)
        self.assertIs(c1, c2)
        pool.release(c2)
        pool.close_all()
        with self.assertRaises(PoolClosedError):
            pool.acquire(timeout=0.1)


if __name__ == "__main__":
    unittest.main()
