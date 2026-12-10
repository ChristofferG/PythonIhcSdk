"""Simulate an IHC controller that is power cycled while the notify thread runs."""

import threading
import time
import unittest

from ihcsdk.ihccontroller import IHCController


class FakeClient:
    """Minimal stand-in for IHCSoapClient with a controllable controller state."""

    def __init__(self):
        self.state = "up"  # up | down | booting | forgot_session
        self.values = {1: False, 2: 0, 3: False}
        self.session_ok = False
        self.enabled = set()
        self.pending = []
        self.lock = threading.Lock()

    # --- controller side helpers -------------------------------------------
    def set_value(self, ihcid, value):
        with self.lock:
            self.values[ihcid] = value
            if self.session_ok and ihcid in self.enabled:
                self.pending.append((ihcid, value))

    def power_cycle(self, booting_attempts=2, mode="booting"):
        """Turn off, then come back through a boot phase."""
        with self.lock:
            self.state = "down"
            self.session_ok = False
            self.enabled = set()
            self.pending = []
            self.values = {
                k: (False if isinstance(v, bool) else 0) for k, v in self.values.items()
            }
        time.sleep(0.05)
        with self.lock:
            self.state = mode
            self._boot_left = booting_attempts

    # --- IHCSoapClient API -------------------------------------------------
    def authenticate(self, username, password):
        with self.lock:
            if self.state == "down":
                return False
            if self.state == "booting":
                self._boot_left -= 1
                if self._boot_left <= 0:
                    self.state = "starting"
                # The real client raised AttributeError on an unexpected body
                raise AttributeError("'NoneType' object has no attribute 'text'")
            self.session_ok = True
            return True

    def enable_runtime_notifications(self, ids):
        with self.lock:
            if self.state == "starting":
                # Login accepted but project not running yet
                self.state = "up"
                return False
            if self.state != "up" or not self.session_ok:
                return False
            for i in ids:
                self.enabled.add(i)
                self.pending.append((i, self.values[i]))
            return True

    def enable_runtime_notification(self, ihcid):
        return self.enable_runtime_notifications([ihcid])

    def wait_for_resource_value_change_list(self, wait=10):
        time.sleep(0.01)
        with self.lock:
            if self.state == "down":
                return False
            if self.state == "forgot_session":
                # Answers, but our session is gone: we just never get changes
                return []
            if not self.session_ok:
                return False
            out, self.pending = self.pending, []
            return out

    def get_runtime_values(self, ids):
        with self.lock:
            if self.state != "up" or not self.session_ok:
                return False
            return {i: self.values[i] for i in ids}

    def close(self):
        pass


def make_controller():
    ctrl = IHCController("http://fake", "u", "p")
    ctrl.client = FakeClient()
    ctrl.retryinterval = 0.02
    ctrl.keepaliveinterval = 0.3
    return ctrl


def wait_until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


class TestReconnect(unittest.TestCase):
    def setUp(self):
        self.ctrl = make_controller()
        self.seen = {}
        self.assertTrue(self.ctrl.authenticate())
        for ihcid in (1, 2):
            self.ctrl.add_notify_event(ihcid, self._cb, delayed=True)

    def tearDown(self):
        self.ctrl.disconnect(timeout=2)

    def _cb(self, ihcid, value):
        self.seen[ihcid] = value

    def _assert_live(self):
        self.ctrl.client.set_value(1, True)
        self.assertTrue(
            wait_until(lambda: self.seen.get(1) is True),
            "change after restart was not received",
        )
        self.assertTrue(self.ctrl._notifythread.is_alive())

    def test_plain_restart(self):
        self.ctrl.client.set_value(1, True)
        self.assertTrue(wait_until(lambda: self.seen.get(1) is True))
        self.ctrl.client.power_cycle(booting_attempts=0, mode="up")
        # value went to False with the reboot, resync should report it
        self.assertTrue(wait_until(lambda: self.seen.get(1) is False))
        self._assert_live()

    def test_restart_with_boot_phase(self):
        self.ctrl.client.power_cycle(booting_attempts=2, mode="booting")
        self.assertTrue(
            wait_until(
                lambda: self.ctrl.client.state == "up" and self.ctrl.client.enabled
            )
        )
        self._assert_live()

    def test_session_silently_forgotten(self):
        self.ctrl.client.power_cycle(booting_attempts=0, mode="forgot_session")
        time.sleep(0.1)
        self.ctrl.client.state = "up"  # controller serves again, session gone
        self.assertTrue(wait_until(lambda: self.ctrl.client.enabled, timeout=3))
        self._assert_live()

    def test_restart_thread_after_disconnect(self):
        self.ctrl.disconnect(timeout=2)
        self.ctrl.add_notify_event(3, self._cb)  # must not raise RuntimeError


if __name__ == "__main__":
    unittest.main()
