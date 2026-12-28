import asyncio
import unittest

from status_announcer import StatusAnnouncer, parse_status_payload


async def until(predicate, timeout=1.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


class ParseStatusPayloadTests(unittest.TestCase):
    def test_valid_payloads(self):
        cases = [
            ("OPEN", ("OPEN", None)),
            (" closed\n", ("CLOSED", None)),
            (b"open", ("OPEN", None)),
            ("OFFLINE", ("OFFLINE", None)),
            ('"OPEN"', ("OPEN", None)),
            ('{"shop-status": "open", "rssi": -60}', ("OPEN", -60)),
            ('{"shop-status": "CLOSED"}', ("CLOSED", None)),
            ('{"shop-status": "OPEN", "rssi": "strong"}', ("OPEN", None)),
            ('{"shop-status": "OPEN", "rssi": true}', ("OPEN", None)),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(parse_status_payload(payload), expected)

    def test_invalid_payloads_are_rejected(self):
        cases = [
            "", "   ", "banana", "OPEN!", "null", "true", "123", "NaN", "[]", '["OPEN"]',
            "{}", '{"foo": "OPEN"}', '{"shop-status": null}', '{"shop-status": 5}',
            '{"shop-status": ["OPEN"]}', '{"shop-status": "maybe"}', "{not json",
            b"\xff\xfe", b"", "[" * 100000,
        ]
        for payload in cases:
            with self.subTest(payload=payload if len(str(payload)) < 40 else "huge"):
                self.assertEqual(parse_status_payload(payload), (None, None))


class StatusAnnouncerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.announcers = []

    async def asyncTearDown(self):
        for announcer in self.announcers:
            await announcer.stop()

    def make(self, send, **kwargs):
        kwargs.setdefault("initial_backoff", 0.01)
        kwargs.setdefault("max_backoff", 0.02)
        announcer = StatusAnnouncer(send, **kwargs)
        announcer.start()
        self.announcers.append(announcer)
        return announcer

    async def test_first_ever_status_is_announced(self):
        sent = []

        async def send(status, rssi):
            sent.append(status)

        announcer = self.make(send)  # nothing was ever announced
        announcer.update("OPEN")
        await until(lambda: sent == ["OPEN"])
        self.assertEqual(announcer.announced, "OPEN")

    async def test_restart_with_unchanged_status_does_not_repost(self):
        sent = []

        async def send(status, rssi):
            sent.append(status)

        announcer = self.make(send, last_announced="OPEN")
        announcer.update("OPEN")  # retained state delivered right after startup
        await asyncio.sleep(0.05)
        self.assertEqual(sent, [])

    async def test_restart_reconciles_status_that_changed_while_bot_was_offline(self):
        # Discord last showed CLOSED, the bot was down, the switch moved to OPEN.
        sent, saved = [], []

        async def send(status, rssi):
            sent.append(status)

        announcer = self.make(send, last_announced="CLOSED", on_announced=saved.append)
        announcer.update("OPEN")  # retained state delivered right after startup

        await until(lambda: sent == ["OPEN"] and saved == ["OPEN"])
        self.assertEqual(announcer.announced, "OPEN")

    async def test_final_state_is_announced_after_in_flight_send(self):
        # CLOSED -> OPEN -> CLOSED, where the final CLOSED arrives while OPEN is still sending.
        sent = []
        started, release = asyncio.Event(), asyncio.Event()

        async def send(status, rssi):
            sent.append(status)
            if len(sent) == 1:
                started.set()
                await release.wait()  # hold the OPEN send pending

        announcer = self.make(send, last_announced="CLOSED")
        announcer.update("OPEN")
        await asyncio.wait_for(started.wait(), 1)

        announcer.update("CLOSED")  # final state, no further MQTT message after this
        release.set()

        await until(lambda: len(sent) == 2 and announcer.announced == "CLOSED")
        await asyncio.sleep(0.05)
        self.assertEqual(sent, ["OPEN", "CLOSED"])

    async def test_flip_back_while_send_in_flight_ends_in_sync(self):
        sent = []
        started, release = asyncio.Event(), asyncio.Event()

        async def send(status, rssi):
            sent.append(status)
            if len(sent) == 1:
                started.set()
                await release.wait()

        announcer = self.make(send, last_announced="OPEN")
        announcer.update("CLOSED")
        await asyncio.wait_for(started.wait(), 1)

        announcer.update("OPEN")
        release.set()

        await until(lambda: len(sent) == 2 and announcer.announced == "OPEN")
        await asyncio.sleep(0.05)
        self.assertEqual(sent, ["CLOSED", "OPEN"])

    async def test_failed_send_is_retried_without_new_mqtt_message(self):
        attempts, delivered, saved = [], [], []
        failing = True

        async def send(status, rssi):
            attempts.append(status)
            if failing:
                raise RuntimeError("discord is down")
            delivered.append(status)

        announcer = self.make(send, last_announced="CLOSED", on_announced=saved.append)
        announcer.update("OPEN")  # first send is forced to fail

        await until(lambda: len(attempts) >= 3)  # it keeps retrying on its own
        self.assertEqual(delivered, [])
        self.assertEqual(saved, [])  # a failed send is never saved as announced

        failing = False  # sending is restored, no new MQTT update is published
        await until(lambda: delivered == ["OPEN"])

        announcer.update("OPEN")  # repeated OPEN payload after success
        await asyncio.sleep(0.05)
        self.assertEqual(delivered, ["OPEN"])  # announced once, no duplicate
        self.assertEqual(saved, ["OPEN"])

    async def test_backoff_is_bounded(self):
        delays = []
        calls = 0

        async def fake_sleep(delay):
            delays.append(delay)
            await asyncio.sleep(0)

        async def send(status, rssi):
            nonlocal calls
            calls += 1
            if calls <= 5:
                raise RuntimeError("down")

        announcer = StatusAnnouncer(
            send, last_announced="CLOSED", initial_backoff=1, max_backoff=4, sleep=fake_sleep
        )
        announcer.start()
        self.announcers.append(announcer)

        announcer.update("OPEN")
        await until(lambda: announcer.announced == "OPEN")
        self.assertEqual(delays, [1, 2, 4, 4, 4])

    async def test_malformed_input_keeps_last_valid_state_intact(self):
        sent = []

        async def send(status, rssi):
            sent.append(status)

        announcer = self.make(send, last_announced="CLOSED")
        announcer.update("OPEN")
        await until(lambda: sent == ["OPEN"])

        for bad in ["", "banana", None, 5, "open ", "OPEN\n", ["OPEN"]]:
            announcer.update(bad)
        await asyncio.sleep(0.05)

        self.assertEqual(sent, ["OPEN"])           # nothing new was announced
        self.assertEqual(announcer.announced, "OPEN")  # baseline untouched

        announcer.update("CLOSED")                 # the next valid status still works
        await until(lambda: sent == ["OPEN", "CLOSED"])

    async def test_malformed_input_before_any_valid_state_announces_nothing(self):
        sent = []

        async def send(status, rssi):
            sent.append(status)

        announcer = self.make(send)
        for bad in ["", "garbage", None]:
            announcer.update(bad)
        await asyncio.sleep(0.05)
        self.assertEqual(sent, [])
        self.assertIsNone(announcer.announced)

    async def test_offline_is_announced_and_cleared_when_switch_returns(self):
        sent = []

        async def send(status, rssi):
            sent.append(status)

        announcer = self.make(send, last_announced="OPEN")
        announcer.update("OFFLINE")  # broker published the switch's last will
        await until(lambda: sent == ["OFFLINE"])

        announcer.update("OPEN")     # switch is back and republished its state
        await until(lambda: sent == ["OFFLINE", "OPEN"])


if __name__ == "__main__":
    unittest.main()