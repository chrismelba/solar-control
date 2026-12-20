"""Home Assistant notifications for Solar Control.

Each alert has a stable key. An alert fires once per episode: notify() is a
no-op while the key is active, clear() dismisses the persistent notification
and re-arms it, forget() re-arms it without dismissing (for informational
alerts the user should keep seeing).
"""

import logging
import os

import requests

logger = logging.getLogger(__name__)


class Notifier:
    def __init__(self, hass_url=None, token=None, notify_service_fn=None):
        self.hass_url = hass_url or os.environ.get('HASS_URL', 'http://supervisor/core')
        self.token = token or os.environ.get('SUPERVISOR_TOKEN')
        # Returns the optional notify service (e.g. 'notify.mobile_app_phone') or None
        self.notify_service_fn = notify_service_fn or (lambda: None)
        self.active = set()

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    def _call(self, domain, service, data):
        try:
            response = requests.post(f"{self.hass_url}/api/services/{domain}/{service}",
                                     headers=self._headers(), json=data, timeout=10)
            response.raise_for_status()
            return True
        except Exception as e:
            logger.error(f"Failed to call {domain}.{service}: {e}")
            return False

    @staticmethod
    def notification_id(key):
        return f"solar_control_{key}"

    def notify(self, key, title, message):
        """Send an alert unless this key is already active."""
        if key in self.active:
            return False
        self.active.add(key)
        logger.warning(f"ALERT [{key}] {title}: {message}")
        self._call('persistent_notification', 'create', {
            'notification_id': self.notification_id(key),
            'title': title,
            'message': message,
        })
        service = (self.notify_service_fn() or '').strip()
        if service:
            name = service.split('.', 1)[1] if service.startswith('notify.') else service
            self._call('notify', name, {'title': title, 'message': message})
        return True

    def clear(self, key):
        """The condition resolved: dismiss the notification and re-arm."""
        if key not in self.active:
            return
        self.active.discard(key)
        self._call('persistent_notification', 'dismiss',
                   {'notification_id': self.notification_id(key)})

    def forget(self, key):
        """Re-arm without dismissing (informational alerts stay visible)."""
        self.active.discard(key)

    def clear_prefix(self, prefix, dismiss=True):
        for key in [k for k in self.active if k.startswith(prefix)]:
            if dismiss:
                self.clear(key)
            else:
                self.forget(key)
