import unittest

from cfgpkg import load_config


class ConfigSchemaTargetTests(unittest.TestCase):
    def test_escaped_dollar_is_not_reexpanded(self):
        schema = {"template": {"type": "str"}}
        cfg = load_config({"template": "$${PORT}"}, schema, env={"PORT": "9999"})
        self.assertEqual(cfg["template"], "${PORT}")

    def test_env_value_containing_placeholder_is_not_reexpanded(self):
        schema = {"msg": {"type": "str"}}
        cfg = load_config(
            {"msg": "val=${RAW}"},
            schema,
            env={"RAW": "${SECRET}", "SECRET": "leaked"},
        )
        self.assertEqual(cfg["msg"], "val=${SECRET}")

    def test_bool_is_rejected_for_int_field(self):
        schema = {"workers": {"type": "int"}}
        with self.assertRaises(TypeError):
            load_config({"workers": True}, schema)

    def test_cyclic_key_reference_raises_value_error(self):
        schema = {"a": {"type": "str"}, "b": {"type": "str"}}
        with self.assertRaises(ValueError):
            load_config({"a": "${b}", "b": "${a}"}, schema)


if __name__ == "__main__":
    unittest.main()
