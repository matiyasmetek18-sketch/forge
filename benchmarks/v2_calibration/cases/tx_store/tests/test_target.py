import unittest

from txstore import TransactionStore


class TxStoreTargetTests(unittest.TestCase):
    def test_rollback_to_savepoint_restores_tag_index(self):
        store = TransactionStore()
        store.begin()
        store.put("k1", 1, {"alpha"})
        store.savepoint("sp1")
        store.put("k1", 2, {"beta"})
        store.put("k2", 3, {"beta"})
        store.rollback_to("sp1")
        self.assertEqual(store.get("k1"), 1)
        self.assertIsNone(store.get("k2"))
        self.assertEqual(store.find_by_tag("alpha"), {"k1"})
        self.assertEqual(store.find_by_tag("beta"), set())
        store.commit()
        self.assertEqual(store.find_by_tag("alpha"), {"k1"})

    def test_rollback_to_earlier_savepoint_discards_later_savepoints(self):
        store = TransactionStore()
        store.begin()
        store.put("k1", 1, {"a"})
        store.savepoint("sp1")
        store.put("k2", 2, {"b"})
        store.savepoint("sp2")
        store.put("k3", 3, {"c"})
        store.rollback_to("sp1")
        with self.assertRaises(KeyError):
            store.rollback_to("sp2")
        store.rollback_to("sp1")
        store.commit()


if __name__ == "__main__":
    unittest.main()
