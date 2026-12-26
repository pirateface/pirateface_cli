"""The plan policy options of pf smart-seed and pf seed --budget, through the public command line.

What a mistake here costs: the server refuses every plan request of the node, or the node downloads what its owner
asked it not to.

    uv run --frozen python -m unittest tests.fleet.test_policy_options -v
"""

import contextlib
import io
import sys
import unittest
from unittest import mock

from pirateface import cli, fleet
from pirateface.fleet.plan import policy_of


class PolicyOptions(unittest.TestCase):
    def policy(self, *options, command=("smart-seed", "--budget", "1G")):
        with mock.patch.object(sys, "argv", ["pf", *command, *options]), mock.patch.object(fleet, "run") as run:
            cli.main()
        return policy_of(run.call_args.args[0])

    def refused(self, *options, command=("smart-seed", "--budget", "1G")):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
            self.policy(*options, command=command)
        self.assertNotIn(stopped.exception.code, (None, 0))
        return f"{err.getvalue()}{stopped.exception.code}"

    def test_without_options_there_is_no_policy(self):
        self.assertIsNone(self.policy())

    def test_both_commands_take_every_option(self):
        options = ("--max-account-copies", "2", "--file-size-gb", "0.5:20", "--avoid-author", "org")
        policy = {"max_account_copies": 2, "file_size_gb": [0.5, 20], "avoid_authors": ["org"]}
        for command in ("smart-seed", "seed"):
            with self.subTest(command=command):
                self.assertEqual(self.policy(*options, command=(command, "--budget", "1G")), policy)

    def test_account_copies(self):
        for value in ("1", "8"):
            with self.subTest(value=value):
                self.assertEqual(self.policy("--max-account-copies", value), {"max_account_copies": int(value)})
        for value in ("0", "9", "-1", "1.5", "two", ""):
            with self.subTest(value=value):
                self.assertIn("from 1 to 8", self.refused(f"--max-account-copies={value}"))

    def test_file_size(self):
        for value, sizes in (("1:50", [1, 50]), ("0:0", [0, 0]), ("5:5", [5, 5])):
            with self.subTest(value=value):
                self.assertEqual(self.policy("--file-size-gb", value), {"file_size_gb": sizes})
        for value in ("50:1", "-1:5", "1", "1:", ":5", "1:2:3", "nan:5", "1:nan", "1:inf", "a:b", ""):
            with self.subTest(value=value):
                self.assertIn("use MIN:MAX", self.refused(f"--file-size-gb={value}"))

    def test_authors_repeat_split_on_commas_and_count_once(self):
        policy = self.policy("--avoid-author", "b,a-1", "--avoid-author", "a-1", "--avoid-author", "c.d, _e")
        self.assertEqual(policy, {"avoid_authors": ["b", "a-1", "c.d", "_e"]})

    def test_author_names(self):
        self.assertEqual(self.policy("--avoid-author", "a" * 96), {"avoid_authors": ["a" * 96]})
        for value in ("", "a,", "-a", ".a", "a b", "org/model", "a" * 97, "\u00e9cole"):
            with self.subTest(value=value):
                self.assertIn("not a Hugging Face author name", self.refused(f"--avoid-author={value}"))

    def test_at_most_100_authors(self):
        names = [f"org{n}" for n in range(101)]
        self.assertEqual(
            self.policy("--avoid-author", ",".join([*names[:100], "org0"])), {"avoid_authors": names[:100]}
        )
        self.assertIn(
            "at most 100", self.refused("--avoid-author", ",".join(names[:100]), "--avoid-author", names[100])
        )

    def test_they_need_a_budget(self):
        for option in (("--max-account-copies", "2"), ("--file-size-gb", "1:5"), ("--avoid-author", "org")):
            with self.subTest(option=option):
                self.assertIn("need a --budget", self.refused(*option, command=("seed", "--build")))
                self.assertIn("require --budget", self.refused(*option, command=("seed", "org/model")))


if __name__ == "__main__":
    unittest.main()
