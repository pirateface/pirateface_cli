"""Which changed files the packing lock refuses. That pf still packs the cases is the packing-lock workflow's job."""

import unittest

from tests.packing.lock import frozen_problems

SPEC, CASES, SCRIPT = "docs/PACKING_SPEC.md", "tests/packing/v1.1.json", "tests/packing/lock.py"
GUARD, CI = ".github/workflows/packing-guard.yml", ".github/workflows/ci.yml"
BUMP = "@@ -1,3 +1,3 @@ x\n a\n-(`User-Agent: pirateface/0.3.17`).\n+(`User-Agent: pirateface/0.3.18`).\n b"


def changed(name, status="modified", patch="@@ -1 +1 @@\n-a\n+b", **more):
    return {"filename": name, "status": status, "patch": patch, "changes": 2, **more}


class FrozenFiles(unittest.TestCase):
    def test_refused(self):
        for file in (
            changed(CASES),
            changed(CASES, "removed"),
            changed("elsewhere.json", "renamed", previous_filename=CASES),
            changed(CASES, patch=None),
            changed(SCRIPT),
            changed(GUARD, "removed"),
            changed(SPEC),
            changed(SPEC, "removed", BUMP),
            changed(SPEC, patch=None),
            changed(SPEC, patch=BUMP + "\n-c\n+d"),
            changed(SPEC, patch="@@ -1,2 +1,2 @@\n-a\n b\n+a"),  # two lines swapped
            changed("docs/PACKING_SPEC_v1.2.md"),
            changed(CI, patch="@@ -1 +1,2 @@\n a\n+  packing-lock:"),
            changed(".github/workflows/new.yml", "added", "@@ -0,0 +1 @@\n+    name: packing-guard"),
            changed(CI, patch=None),
        ):
            with self.subTest(file=file):
                self.assertEqual(len(frozen_problems([file])), 1)

    def test_allowed(self):
        files = [
            changed(SPEC, patch=BUMP),
            changed("docs/PACKING_SPEC_v1.2.md", "added"),
            changed("tests/packing/v1.2.json", "added", None),
            changed(CI),
            changed("src/pirateface/_internal/skip.py"),
        ]
        self.assertEqual(frozen_problems(files), [])


if __name__ == "__main__":
    unittest.main()
