"""stream_gateway 的启动逻辑:什么时候启用、没启用时 rclone 仍连 zurg、退出后会被拉起。"""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import stream_gateway as sg


class Start(unittest.TestCase):
    def setUp(self):
        self.log = mock.Mock()
        self.runs = []
        self.third = threading.Event()

        def factory(_logger):
            def start_process(name, cwd, command):
                self.runs.append(command)
                if len(self.runs) >= 3:
                    self.third.set()
                    threading.Event().wait()  # 第三次起就一直活着
                return mock.Mock(wait=lambda: 1)
            return mock.Mock(start_process=start_process)
        self.factory = factory

    def start(self, env, exists=True):
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch('stream_gateway.os.path.exists', return_value=exists), \
                mock.patch.object(sg, 'RESTART_DELAY', 0):
            port = sg.start('8800', self.log, self.factory)
            if port:
                self.assertTrue(self.third.wait(5), "退出后没有被拉起")
                self.assertEqual(os.environ['STREAMGW_ZURG'], 'http://127.0.0.1:8800')
                self.assertEqual(os.environ['STREAMGW_LISTEN'], '0.0.0.0:8801')
            return port

    def test_enabled_and_restarted(self):
        self.assertEqual(self.start({'STREAM_GATEWAY_PORT': '8801'}), '8801')

    def test_disabled_by_default(self):
        self.assertIsNone(self.start({}))
        self.assertEqual(self.runs, [])

    def test_missing_binary_says_so(self):
        self.assertIsNone(self.start({'STREAM_GATEWAY_PORT': '8801'}, exists=False))
        self.log.error.assert_called_once()

    def test_refuses_with_zurg_password(self):
        self.assertIsNone(self.start({'STREAM_GATEWAY_PORT': '8801', 'ZURG_USER': 'x'}))
        self.log.error.assert_called_once()


if __name__ == '__main__':
    unittest.main()
