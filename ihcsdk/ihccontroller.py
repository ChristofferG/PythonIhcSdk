"""
Wraps the ihcclient in a more user friendly interface to handle lost connection.

Notify thread to handle change notifications
"""

# pylint: disable=invalid-name, bare-except, too-many-instance-attributes
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any, Literal

import requests

from ihcsdk.ihcclient import IHCSTATE_READY, IHCSoapClient

_LOGGER = logging.getLogger(__name__)


class IHCController:
    """
    Implements the notification thread.

    will re-authenticate if needed.
    """

    def __init__(self, url: str, username: str, password: str) -> None:
        """Initialize the IHC controller with connection data."""
        self.client = IHCSoapClient(url)
        self.reauthenticatetimeout = 30
        self.retryinterval = 10
        self._username = username
        self._password = password
        self._ihcevents = {}
        self._ihcvalues = {}
        self._notifythread = threading.Thread(target=self._notify_fn)
        self._notifyrunning = False
        self._newnotifyids = []
        self._project = None
        self._mutex = threading.Lock()
        # If no changes are received for this many seconds, the notify thread
        # checks that the controller still knows our session/notifications.
        # Set to 0 to disable.
        self.keepaliveinterval = 300
        self._resync_needed = False

    @staticmethod
    def is_ihc_controller(url: str) -> bool:
        """Will return True if the url respods like an IHC controller."""
        client = IHCSoapClient(url)
        try:
            response = client.connection.session.get(
                f"{url}/wsdl/controller.wsdl",
                verify=False,
                timeout=client.connection.timeout,
            )
            if response.status_code != HTTPStatus.OK:
                return False
            if not response.headers.get("content-type").startswith("text/xml"):
                return False
            return not response.text.find("getIHCProject") < 0
        except requests.exceptions.RequestException as exp:
            _LOGGER.warning("is_ihc_controller %s", exp)
            return False
        finally:
            client.close()

    def authenticate(self) -> bool:
        """
        Authenticate and enable the registered notifications.

        Only return True if both the login and the re-enabling of the
        notifications succeeded. Never raises.
        """
        with self._mutex:
            _LOGGER.debug("Authenticating login on ihc controller")
            try:
                if not self.client.authenticate(self._username, self._password):
                    _LOGGER.debug("Authentication failed")
                    return False
                _LOGGER.debug("Authentication was successful")
                if self._ihcevents and not self.client.enable_runtime_notifications(
                    list(self._ihcevents.keys())
                ):
                    # This can happen if the controller accepts logins before
                    # the project is running (e.g. right after a reboot)
                    _LOGGER.debug("Enabling notifications after login failed")
                    return False
            except Exception:
                _LOGGER.debug("Exception while authenticating", exc_info=True)
                return False
            # Any pending ids were enabled above
            self._newnotifyids = []
            self._resync_needed = True
            return True

    def disconnect(self, timeout: float | None = 60) -> None:
        """Disconnect by stopping the notification thread. And closing the client."""
        self._notifyrunning = False
        thread = self._notifythread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            # wait for notify thread to finish
            thread.join(timeout)
            if thread.is_alive():
                _LOGGER.warning("The notification thread did not stop in time")
        self.client.close()

    def get_runtime_value(
        self, ihcid: int
    ) -> bool | int | float | str | datetime | None:
        """Get runtime value with re-authenticate if needed."""
        value = self.client.get_runtime_value(ihcid)
        if value is not None:
            return value
        # if we did not get a value we will try to re-authenticate and try again
        self.re_authenticate()
        return self.client.get_runtime_value(ihcid)

    def get_runtime_values(self, ihcids: list[int]) -> dict[int, Any] | Literal[False]:
        """Get runtime value with re-authenticate if needed."""
        value = self.client.get_runtime_values(ihcids)
        if value is not None:
            return value
        self.re_authenticate()
        return self.client.get_runtime_values(ihcids)

    def cycle_bool_value(self, resourceid: int) -> bool | None:
        """Turn a booelan resource On and back Off."""
        value = self.client.cycle_bool_value(resourceid)
        if value is not None:
            return value
        self.re_authenticate()
        return self.client.cycle_bool_value(resourceid)

    def set_runtime_value_bool(self, ihcid: int, value: bool) -> bool:
        """Set bool runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_bool(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_bool(ihcid, value)

    def set_runtime_value_int(self, ihcid: int, value: int) -> bool:
        """Set integer runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_int(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_int(ihcid, value)

    def set_runtime_value_float(self, ihcid: int, value: float) -> bool:
        """Set float runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_float(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_float(ihcid, value)

    def set_runtime_value_timer(self, ihcid: int, value: int) -> bool:
        """Set timer runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_timer(ihcid, value):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_timer(ihcid, value)

    def set_runtime_value_time(
        self, ihcid: int, hours: int, minutes: int, seconds: int
    ) -> bool:
        """Set time runtime value with re-authenticate if needed."""
        if self.client.set_runtime_value_time(ihcid, hours, minutes, seconds):
            return True
        self.re_authenticate()
        return self.client.set_runtime_value_time(ihcid, hours, minutes, seconds)

    def get_project(self, insegments: bool = True) -> str:
        """Get the ihc project and make sure controller is ready before."""
        with self._mutex:
            if self._project is None:
                if self.client.get_state() != IHCSTATE_READY:
                    ready = self.client.wait_for_state_change(IHCSTATE_READY, 10)
                    if ready != IHCSTATE_READY:
                        return None
                if insegments:
                    self._project = self.client.get_project_in_segments()
                else:
                    self._project = self.client.get_project()
        return self._project

    def add_notify_event(
        self,
        resourceid: int,
        callback: Callable[[int, bool | float | str | datetime], None],
        delayed: bool = False,
    ) -> bool:
        """
        Add a notify callback for a specified resource id.

        If delayed is set to true the enable request will be send from the
        notofication thread
        """
        with self._mutex:
            if resourceid in self._ihcevents:
                self._ihcevents[resourceid].append(callback)
            else:
                self._ihcevents[resourceid] = [callback]
                if delayed:
                    self._newnotifyids.append(resourceid)
                elif not self.client.enable_runtime_notification(resourceid):
                    return False
            if not self._notifyrunning:
                self._notifyrunning = True
                if self._notifythread.is_alive() or self._notifythread.ident:
                    # A thread can only be started once (e.g. after disconnect)
                    self._notifythread = threading.Thread(
                        target=self._notify_fn, daemon=True
                    )
                self._notifythread.start()

            return True

    def _notify_fn(self) -> None:
        """Notify thread function."""
        _LOGGER.debug("Starting notify thread")
        lastactivity = time.monotonic()
        while self._notifyrunning:
            # Nothing in this loop may escape, otherwise the thread dies and
            # no more changes are ever received
            try:
                if self._resync_needed:
                    self._resync()

                with self._mutex:
                    # Are there are any new ids to be added?
                    enabled = True
                    if self._newnotifyids:
                        enabled = self.client.enable_runtime_notifications(
                            self._newnotifyids
                        )
                        if enabled:
                            self._newnotifyids = []

                changes = (
                    self.client.wait_for_resource_value_change_list()
                    if enabled
                    else False
                )
                if changes is False:
                    _LOGGER.warning("Lost connection to IHC controller, reconnecting")
                    self.re_authenticate(notify=True)
                    lastactivity = time.monotonic()
                    continue
                if changes:
                    lastactivity = time.monotonic()
                elif (
                    self.keepaliveinterval
                    and time.monotonic() - lastactivity > self.keepaliveinterval
                ):
                    lastactivity = time.monotonic()
                    self._keepalive()
                for ihcid, value in changes:
                    self._dispatch(ihcid, value)
            except Exception:
                _LOGGER.exception("Exception in notify thread")
                self._safe_re_authenticate()
                lastactivity = time.monotonic()
        _LOGGER.debug("Notify thread stopped")

    def _safe_re_authenticate(self) -> None:
        """Re-authenticate from the notify thread, never raising."""
        while self._notifyrunning:
            try:
                self.re_authenticate(notify=True)
            except Exception:
                _LOGGER.exception("Exception while re-authenticating")
                time.sleep(self.retryinterval)
            else:
                return

    def _keepalive(self) -> None:
        """
        Check the session when no changes have been received for a while.

        Re-enabling the notifications fails if the controller has forgotten
        our session (e.g. after a reboot that we did not notice), and it is
        harmless if everything is fine.
        """
        with self._mutex:
            ids = list(self._ihcevents.keys())
            ok = not ids or self.client.enable_runtime_notifications(ids)
        if not ok:
            _LOGGER.warning("IHC controller session lost, reconnecting")
            self.re_authenticate(notify=True)

    def _resync(self) -> None:
        """
        Read all registered values after a (re)connect.

        Values may have changed while we were disconnected, or the controller
        may have been restarted with all outputs off.
        """
        self._resync_needed = False
        ids = list(self._ihcevents.keys())
        if not ids:
            return
        values = self.client.get_runtime_values(ids)
        if not values:
            _LOGGER.debug("Could not read values after reconnect")
            return
        for ihcid, value in values.items():
            self._dispatch(ihcid, value)

    def _dispatch(self, ihcid: int, value: Any) -> None:
        """Call the callbacks of a resource if its value changed."""
        changed = ihcid not in self._ihcvalues or value != self._ihcvalues[ihcid]
        self._ihcvalues[ihcid] = value
        if not changed:
            return
        callbacks = list(self._ihcevents.get(ihcid, ()))
        if not callbacks:
            return
        for callback in callbacks:
            try:
                callback(ihcid, value)
            except Exception:
                _LOGGER.exception("Exception in notify callback for %s", ihcid)

    def re_authenticate(self, notify: bool = False) -> bool:
        """
        Authenticate again after failure.

        Keep trying with 10 sec interval. If called from the notify thread
        we will not have a timeout, but will end if the notify thread has
        been cancled.
        Will return True if authentication was successful.
        """
        timeout = datetime.now() + timedelta(seconds=self.reauthenticatetimeout)  # noqa: DTZ005
        while True:
            _LOGGER.debug("Reauthenticating login on ihc controller")
            if self.authenticate():
                return True
            _LOGGER.debug(
                "Authenticate failed, reauthenticating login on ihc controller in 10s"
            )

            # if called from the notify and notify a cancled we do not want to retry
            if notify:
                if not self._notifyrunning:
                    return False
            elif timeout and datetime.now() > timeout:  # noqa: DTZ005
                return False
            # wait before we try to authenticate again
            time.sleep(self.retryinterval)
