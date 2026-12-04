import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from uuid import uuid4

from display import Display, DisplayUnavailable


class DisplayTests(unittest.TestCase):
    def test_reload_needs_an_ack_from_the_new_document(self):
        screen = Display()
        old, new = str(uuid4()), str(uuid4())
        screen.heartbeat(old, None)
        with ThreadPoolExecutor(1) as pool:
            change = pool.submit(screen.reload)
            with screen.changed:
                self.assertTrue(screen.changed.wait_for(lambda: screen.pending, timeout=2))
            ticket = screen.heartbeat(old, None)["reload"]
            self.assertIsNotNone(ticket)
            screen.heartbeat(old, ticket)
            screen.heartbeat(new, str(uuid4()))
            self.assertFalse(change.done())
            self.assertIsNone(screen.heartbeat(new, ticket)["reload"])
            change.result(timeout=2)
        self.assertIsNone(screen.heartbeat(new, ticket)["reload"])

    def test_offline_reload_does_not_queue_an_action(self):
        screen = Display()
        with self.assertRaises(DisplayUnavailable):
            screen.operate("reload")
        self.assertIsNone(screen.heartbeat(str(uuid4()), None)["reload"])

    def test_disable_changes_only_autostart_and_reads_it_back(self):
        screen = Display()
        screen.systemctl = Mock(
            side_effect=["", "LoadState=loaded\nActiveState=active\nUnitFileState=disabled"]
        )
        self.assertEqual(
            screen.operate("disable"), {"autostart": False, "running": True, "online": False}
        )
        self.assertEqual(screen.systemctl.call_args_list[0].args, ("disable",))
