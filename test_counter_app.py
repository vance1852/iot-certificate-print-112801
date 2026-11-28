"""柜台应用与回放服务的端到端连接测试。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from counter_app import FeedClient, build_engine
from device_feed import DeviceFeed, load_messages


class CounterAppHttpTests(unittest.TestCase):
    def test_drain_polls_all_events_and_decisions_return_to_outbox(self):
        messages = load_messages("fixtures/shift.ndjson")
        with TemporaryDirectory() as directory:
            outbox = Path(directory) / "sent.ndjson"
            with DeviceFeed(0, messages, outbox) as service:
                thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                root = f"http://127.0.0.1:{service.server_address[1]}"
                try:
                    engine = build_engine("fixtures/site.json")
                    client = FeedClient(root)
                    after = client.drain(engine, max_polls=5)
                finally:
                    service.shutdown()
                    thread.join(timeout=2)

            self.assertEqual(after, len(messages))
            self.assertEqual(engine.violations, [])
            self.assertEqual(engine.sheets["F003"].handed["counter"], "S2")
            sent = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(sent)
            channels = {row["device"] for row in sent}
            self.assertTrue(channels <= set(["desk", "printer", "optical"]))
            actions = {row["payload"]["action"] for row in sent}
            # 关键决策都回发到了设备通道
            self.assertIn("handover_recorded", actions)
            self.assertIn("quarantine", actions)
            self.assertIn("assign_paper", actions)
            # 回发消息使用登记设备
            self.assertTrue(all(row["device"] in service.devices for row in sent))


if __name__ == "__main__":
    unittest.main()
