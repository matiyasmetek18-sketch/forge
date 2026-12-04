import unittest

from cfgpkg import load_config


class ConfigSchemaRegressionTests(unittest.TestCase):
    def test_env_and_defaults_and_bounds(self):
        schema = {
            "host": {"type": "str", "default": "localhost"},
            "port": {"type": "int", "min": 1, "max": 65535},
            "debug": {"type": "bool", "default": False},
        }
        cfg = load_config({"port": "${APP_PORT:8080}", "debug": "true"}, schema, env={"APP_PORT": "9000"})
        self.assertEqual(cfg, {"host": "localhost", "port": 9000, "debug": True})

    def test_unknown_and_missing_required_keys(self):
        schema = {"port": {"type": "int", "required": True}}
        with self.assertRaises(ValueError):
            load_config({"extra": 1, "port": 80}, schema)
        with self.assertRaises(ValueError):
            load_config({}, schema)


if __name__ == "__main__":
    unittest.main()
