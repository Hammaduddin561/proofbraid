"""The code a task names, or a traceback points at, must reach the model."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid.propose import build_prompt, retrieve_for_task  # noqa: E402

BUFFER = ("class Buffer:\n    def next_line(self):\n        return self.cut(1)\n\n"
          "    def cut(self, count):\n        return count\n\n"
          "    def run(self):\n        return self.next_line()\n")
OTHER = "class Other:\n    def run(self):\n        return 'line buffer returns stray'\n"
NOISE = "def buffer_{0}(line):\n    '''returns lines cut short, stray buffer'''\n    return line\n"


class TestNamedSymbols(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        files = {"pkg/buf.py": BUFFER, "pkg/other.py": OTHER,
                 "test_buf.py": "from pkg.buf import Buffer\n\n\n"
                                "def test_next_line():\n    assert Buffer().next_line() == 1\n"}
        files.update({f"docs/n{i}.py": NOISE.format(i) for i in range(12)})
        for rel, text in files.items():
            (self.root / rel).parent.mkdir(exist_ok=True)
            (self.root / rel).write_text(text)
        self.graph = graph_mod.index_repo(self.root)

    def named(self, task):
        return [f"{sym.file}:{sym.name}" for sym in graph_mod.named_symbols(self.graph, task)]

    def test_named_method_reaches_the_prompt(self):
        task = "Buffer.next_line returns lines cut short and a stray buffer; fix it"
        graph, spans, report = retrieve_for_task(self.root, task)
        self.assertEqual(spans[0].name, "next_line")
        self.assertEqual(report["named"][0], "pkg/buf.py:next_line")
        self.assertIn("return self.cut(1)", build_prompt(task, spans, self.root, graph=graph))

    def test_class_picks_between_equal_names(self):
        self.assertEqual(self.named("Other.run is wrong"),
                         ["pkg/other.py:run", "pkg/other.py:Other"])

    def test_plain_words_name_nothing(self):
        self.assertEqual(self.named("cut the run short and return other lines"), [])
        self.assertEqual(self.named("fix cut()"), ["pkg/buf.py:cut"])

    def test_innermost_library_frame_comes_first(self):
        task = ("fix this:\ntest_buf.py:5: in test_next_line\npkg/buf.py:3: in x\n"
                "pkg/buf.py:6: in y\nE   ValueError")
        self.assertEqual(self.named(task)[:2], ["pkg/buf.py:cut", "pkg/buf.py:next_line"])


if __name__ == "__main__":
    unittest.main()
