"""main.kernel_kwargs — the config.json "kernel" block.

A typo in config.json must never stop the daemon booting, so every bad value
falls back to the Kernel's own default with a warning. auto_resume is the one
that matters most: each resume is another ~60-90s of a finite Max quota, so it
stays off unless explicitly set to a real boolean.
"""

import unittest

from ymir.main import kernel_kwargs


class _Log:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *args):
        self.warnings.append(msg % args if args else msg)


class KernelKwargsTest(unittest.TestCase):
    def setUp(self):
        self.log = _Log()

    def test_absent_block_means_all_defaults(self):
        self.assertEqual(kernel_kwargs({}, self.log), {})
        self.assertEqual(self.log.warnings, [])

    def test_full_block_is_read(self):
        out = kernel_kwargs(
            {"kernel": {"max_runtime_s": 900, "max_resumes": 3, "auto_resume": True}},
            self.log,
        )
        self.assertEqual(out, {"max_runtime_s": 900.0, "max_resumes": 3,
                               "auto_resume": True})
        self.assertEqual(self.log.warnings, [])

    def test_partial_block_only_overrides_what_it_names(self):
        self.assertEqual(kernel_kwargs({"kernel": {"max_resumes": 5}}, self.log),
                         {"max_resumes": 5})

    def test_auto_resume_requires_a_real_bool(self):
        # "true"/1 are the classic JSON-by-hand mistakes. Silently accepting
        # them would start spending quota on resumes he never enabled.
        for bad in ("true", 1, "yes", None):
            log = _Log()
            out = kernel_kwargs({"kernel": {"auto_resume": bad}}, log)
            self.assertNotIn("auto_resume", out, f"{bad!r} must not enable resume")
            self.assertTrue(log.warnings)

    def test_auto_resume_false_is_honoured_not_treated_as_absent(self):
        out = kernel_kwargs({"kernel": {"auto_resume": False}}, self.log)
        self.assertEqual(out, {"auto_resume": False})

    def test_garbage_values_fall_back_with_a_warning(self):
        out = kernel_kwargs(
            {"kernel": {"max_resumes": "lots", "max_runtime_s": "soon"}}, self.log
        )
        self.assertEqual(out, {})
        self.assertEqual(len(self.log.warnings), 2)

    def test_negative_values_are_refused(self):
        out = kernel_kwargs({"kernel": {"max_runtime_s": -1, "max_resumes": -3}},
                            self.log)
        self.assertEqual(out, {})
        self.assertEqual(len(self.log.warnings), 2)

    def test_non_object_block_is_ignored_not_fatal(self):
        for bad in ("on", 42, ["max_resumes"]):
            log = _Log()
            self.assertEqual(kernel_kwargs({"kernel": bad}, log), {})
            self.assertTrue(log.warnings)

    def test_kwargs_are_accepted_by_the_real_kernel_signature(self):
        # Guards against drift: if a Kernel param is renamed, this fails here
        # rather than at boot on his live machine.
        import inspect

        from ymir.kernel.process import Kernel

        params = inspect.signature(Kernel.__init__).parameters
        for key in ("max_runtime_s", "max_resumes", "auto_resume"):
            self.assertIn(key, params, f"Kernel lost the {key} parameter")


if __name__ == "__main__":
    unittest.main()
