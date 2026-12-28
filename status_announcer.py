import asyncio
import json

# OFFLINE is published by the broker (the switch's "last will") when the switch
# disappears, so the bot can show that the last known state may no longer be true.
VALID_STATUSES = ("OPEN", "CLOSED", "OFFLINE")


def parse_status_payload(raw):
    """Parse an MQTT payload into (status, rssi).

    Accepts plain text ("OPEN") or JSON ({"shop-status": "OPEN", "rssi": -60}).
    Returns (None, None) for anything that isn't a valid status, so a bad
    message can never change what the bot believes or announces.
    """
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode(errors="replace")
    text = str(raw).strip()

    status = text
    rssi = None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        pass  # not JSON: treat the payload as plain text
    else:
        if isinstance(data, dict):
            status = data.get("shop-status")
            rssi = data.get("rssi")
        elif isinstance(data, str):
            status = data
        else:
            return None, None  # numbers, lists, null, true/false...

    if not isinstance(status, str):
        return None, None
    status = status.strip().upper()
    if status not in VALID_STATUSES:
        return None, None

    if isinstance(rssi, bool) or not isinstance(rssi, (int, float)):
        rssi = None
    return status, rssi


class StatusAnnouncer:
    """Keeps the Discord channel in sync with the latest shop status.

    - update() is called on the event loop for every valid status read from MQTT.
    - `last_announced` is what Discord was last known to show (restored from disk
      by the bot). If the switch reports something different at startup, that
      state is announced; if nothing was ever announced, the current state is.
    - A single worker task does all the sending, so announcements are strictly ordered.
    - Only the newest status matters: if the status changes while a send is in
      flight, the worker sends the newest one right after the current send ends.
    - A failed send is retried with the latest status and a bounded exponential
      backoff, without needing another MQTT message.
    - `on_announced(status)` is called after every successful send so the bot can
      persist what Discord shows. It is never called for a failed send.

    `send` is an async callable `send(status, rssi)` that raises if the message
    could not be delivered.
    """

    def __init__(
        self,
        send,
        *,
        last_announced=None,
        on_announced=None,
        initial_backoff=1.0,
        max_backoff=60.0,
        sleep=asyncio.sleep,
    ):
        self._send = send
        self._on_announced = on_announced
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._sleep = sleep
        self._announced = last_announced if last_announced in VALID_STATUSES else None
        self._desired = None  # newest valid status from the switch
        self._rssi = None
        self._wake = asyncio.Event()
        self._task = None

    @property
    def announced(self):
        return self._announced

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def update(self, status, rssi=None):
        """Record the newest status. Must be called on the event loop thread."""
        if status not in VALID_STATUSES:
            print(f"[shop] ignoring invalid status: {status!r}")
            return

        if status != self._desired:
            print(f"[shop] state changed: {status}")
        self._desired = status
        self._rssi = rssi
        self._wake.set()

    async def _run(self):
        backoff = self._initial_backoff
        while True:
            await self._wake.wait()
            self._wake.clear()

            while self._desired != self._announced:
                target, rssi = self._desired, self._rssi
                try:
                    await self._send(target, rssi)
                except Exception as e:
                    print(
                        f"[discord] failed to send {target}: {type(e).__name__}: {e}. "
                        f"Retrying in {backoff:g}s"
                    )
                    await self._sleep(backoff)
                    backoff = min(backoff * 2, self._max_backoff)
                    continue

                self._announced = target
                backoff = self._initial_backoff
                if self._on_announced is not None:
                    try:
                        self._on_announced(target)
                    except Exception as e:
                        print(f"[shop] could not save the announced state: {type(e).__name__}: {e}")