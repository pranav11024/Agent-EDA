import unittest

from agents.registry import REGISTRY, get_agent_spec


class TestRegistry(unittest.TestCase):
    def test_names_are_unique(self):
        names = [spec.name for spec in REGISTRY]
        self.assertEqual(len(names), len(set(names)))

    def test_synth_and_openroad_are_implemented_with_callable_build(self):
        for name in ("synth_agent", "openroad_agent", "klayout_agent"):
            spec = get_agent_spec(name)
            self.assertIsNotNone(spec, f"{name} not registered")
            self.assertEqual(spec.status, "implemented")
            self.assertTrue(callable(spec.build))

    def test_all_specs_have_nonempty_descriptions(self):
        for spec in REGISTRY:
            self.assertTrue(spec.description.strip())

    def test_get_agent_spec_returns_none_for_unknown_name(self):
        self.assertIsNone(get_agent_spec("does_not_exist"))


if __name__ == "__main__":
    unittest.main()
