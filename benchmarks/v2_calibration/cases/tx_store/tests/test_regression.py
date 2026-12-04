import unittest

from txstore import TransactionStore


class TxStoreRegressionTests(unittest.TestCase):
    def test_commit_and_full_rollback_and_overwrite(self):
        store = TransactionStore()
        store.begin()
        store.put("u1", "alice", {"active", "admin"})
        store.commit()
        self.assertEqual(store.find_by_tag("admin"), {"u1"})

        store.begin()
        store.put("u1", "alice2", {"active"})
        store.delete("u1")
        store.rollback()
        self.assertEqual(store.get("u1"), "alice")
        self.assertEqual(store.find_by_tag("admin"), {"u1"})


if __name__ == "__main__":
    unittest.main()
