import unittest

from dscodebench.value_codec import type_module_name


class TestModuleName(unittest.TestCase):
    def test_builtin_and_scientific_module_names(self):
        self.assertEqual(type_module_name(int), "builtins")
        class Scientific: pass
        Scientific.__module__ = "scipy.stats._example"
        self.assertEqual(type_module_name(Scientific), "scipy.stats._example")

    def test_missing_or_nonstring_module_cannot_claim_scientific_identity(self):
        class MissingMeta(type):
            def __getattribute__(cls, name):
                if name == "__module__":
                    raise AttributeError(name)
                return super().__getattribute__(name)
        class Missing(metaclass=MissingMeta): pass
        self.assertEqual(type_module_name(Missing), "")
        class Forged: pass
        Forged.__module__ = 42
        self.assertEqual(type_module_name(Forged), "")
