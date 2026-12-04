import unittest

from depsched import schedule


class DepSchedulerTargetTests(unittest.TestCase):
    def test_transitive_priority_inheritance_prioritizes_critical_chain(self):
        tasks = {
            "setup_low": {"deps": [], "priority": 1, "cost": 2},
            "mid": {"deps": ["setup_low"], "priority": 2, "cost": 2},
            "critical_leaf": {"deps": ["mid"], "priority": 100, "cost": 2},
            "side_task": {"deps": [], "priority": 50, "cost": 2},
        }
        waves = schedule(tasks, capacity=2)
        self.assertEqual(waves[0], ["setup_low"])
        self.assertEqual(waves[1], ["mid"])

    def test_tie_breaking_is_lexicographical(self):
        tasks = {
            "b": {"deps": [], "priority": 10, "cost": 1},
            "a": {"deps": [], "priority": 10, "cost": 1},
        }
        self.assertEqual(schedule(tasks, capacity=1), [["a"], ["b"]])


if __name__ == "__main__":
    unittest.main()
