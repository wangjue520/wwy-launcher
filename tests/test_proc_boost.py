"""启动器起的实例进程不被 Windows 当后台程序降速：用真的子进程，设完再从系统读回来。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import subprocess
import sys
import unittest

import proc_boost as pb  # noqa: E402

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
IDLE, BELOW_NORMAL, NORMAL = 0x40, 0x4000, 0x20


@unittest.skipUnless(os.name == "nt", "只在 Windows 上有这回事")
class BoostTest(unittest.TestCase):
    def spawn(self, flags=0):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=NO_WINDOW | flags)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def priority(self, p):
        return pb._k32().GetPriorityClass(int(p._handle))

    def test_fresh_process_is_left_to_system(self):
        p = self.spawn()
        self.assertEqual(pb.state(p.pid), (False, False))      # 没人说过话：系统自己看着办（后台就降）

    def test_boost_by_handle_reads_back(self):
        p = self.spawn()
        self.assertTrue(pb.boost_handle(p._handle))
        self.assertEqual(pb.state(p.pid), (True, False))       # 已经说明：这一项归我们管，状态是不节流

    def test_boost_by_pid(self):
        p = self.spawn()
        self.assertTrue(pb.boost_pid(p.pid))
        self.assertEqual(pb.state(p.pid), (True, False))

    def test_low_priority_back_to_normal_but_never_raised(self):
        low = self.spawn(BELOW_NORMAL)
        self.assertEqual(self.priority(low), BELOW_NORMAL)
        pb.boost_handle(low._handle)
        self.assertEqual(self.priority(low), NORMAL)
        normal = self.spawn()
        pb.boost_handle(normal._handle)
        self.assertEqual(self.priority(normal), NORMAL)

    def test_bad_input_is_harmless(self):
        self.assertFalse(pb.boost_handle(None))
        self.assertFalse(pb.boost_pid(0))
        self.assertFalse(pb.boost_pid(4_000_000_000))
        self.assertIsNone(pb.state(4_000_000_000))


if __name__ == "__main__":
    unittest.main()
