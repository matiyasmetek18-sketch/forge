import unittest

from depsched import CycleError, schedule


class DepSchedulerRegressionTests(unittest.TestCase):
    def test_cycle_and_capacity_errors(self):
        with self.assertRaises(CycleError):
            schedule({"a": {"deps": ["b"]}, "b": {"deps": ["a"]}}, capacity=2)
        with self.assertRaises(ValueError):
            schedule({"a": {"deps": [], "cost": 5}}, capacity=4)

    def test_diamond_respects_dependencies(self):
        tasks = {
            "root": {"deps": [], "priority": 1, "cost": 1},
            "left": {"deps": ["root"], "priority": 1, "cost": 1},
            "right": {"deps": ["root"], "priority": 1, "cost": 1},
            "sink": {"deps": ["left", "right"], "priority": 1, "cost": 1},
        }
        waves = schedule(tasks, capacity=2)
        self.assertEqual(waves[0], ["root"])
        self.assertEqual(set(waves[1]), {"left", "right"})
        self.assertEqual(waves[2], ["sink"])


if __name__ == "__main__":
    unittest.main()
