"""Run with: python -m unittest discover tests"""
import logging
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import photo_copier as app

log = logging.getLogger("test")
log.addHandler(logging.NullHandler())
log.propagate = False


class Copying(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.disc, self.dest = self.tmp / "disc", self.tmp / "saved"
        self.disc.mkdir()
        self.dest.mkdir()
        for n in range(6):
            (self.disc / f"{n}.jpg").write_bytes(bytes([n]) * 10)

    def process(self):
        app.process_disc(self.disc, self.dest, "D", log, threading.Event())
        return app.BOARD.entries[str(self.disc)]

    def test_copies_then_skips(self):
        self.assertEqual(self.process()["copied"], 6)
        self.assertEqual(self.process()["skipped"], 6)

    def test_removed_disc_stops_with_one_notice(self):
        real = shutil.copy2

        def pull(src, dst):
            if src.name == "3.jpg":
                shutil.rmtree(self.disc)
            return real(src, dst)
        with mock.patch.object(app.shutil, "copy2", pull), mock.patch.object(app, "notify") as notice:
            entry = self.process()
        self.assertEqual((entry["state"], entry["copied"], entry["failed"]), ("failed", 3, 1))
        notice.assert_called_once()

    def test_unreadable_folder_is_a_failure(self):
        def find(root, errors):
            errors.append(OSError(5, "bad", "folder"))
            return iter([])
        with mock.patch.object(app, "find_photos", find):
            self.assertEqual(self.process()["state"], "failed")

    def test_removed_disc_notifies(self):
        discs = iter([("PHOTOS", 1), None])

        def signature(root):
            try:
                return next(discs)
            except StopIteration:
                raise KeyboardInterrupt
        with mock.patch.multiple(app, optical_drives=lambda: ["E:\\"], disc_signature=signature,
                                 process_disc=mock.DEFAULT, notify=mock.DEFAULT, POLL_SECONDS=0) as fakes:
            with self.assertRaises(KeyboardInterrupt):
                app.watch(self.dest, log)
        fakes["process_disc"].assert_called_once()
        self.assertEqual(fakes["notify"].call_args[0][0], "PHOTOS ejected")


class VirtualDrives(unittest.TestCase):
    def test_descriptor(self):
        def descriptor(bus, name=b""):
            return bytes(28) + bus.to_bytes(4, "little") + bytes(8) + name
        self.assertTrue(app.descriptor_is_virtual(descriptor(15)))
        self.assertTrue(app.descriptor_is_virtual(descriptor(1, b"Msft\0Virtual DVD-ROM\0")))
        self.assertFalse(app.descriptor_is_virtual(descriptor(7, b"HL-DT-ST\0DVDRAM\0")))


if __name__ == "__main__":
    unittest.main()
