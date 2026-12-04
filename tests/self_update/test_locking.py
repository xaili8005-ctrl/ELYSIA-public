"""Cross-process update lock tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from self_update.locking import UpdateLock, UpdateLocked


class UpdateLockTests(unittest.TestCase):
    def test_only_one_holder_can_enter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "update.lock"
            with UpdateLock(path):
                with self.assertRaises(UpdateLocked):
                    with UpdateLock(path):
                        self.fail("second lock unexpectedly acquired")
            with UpdateLock(path):
                pass


if __name__ == "__main__":
    unittest.main()
