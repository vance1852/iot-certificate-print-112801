"""签领柜台应用：接通合成打印控制器、光学读出和柜台设备通道。

通过 device_feed 的 HTTP 回放读取设备信封，交给 hall.HallEngine 处理，
并把引擎产生的决策发回 /outbox。也可直接消费本地 ndjson 做离线回放。
仅使用标准库。

子命令：
  replay   回放整条班次，输出办件、实物、窗口与违规总览
  watch    长轮询 HTTP 通道，按游标持续接入并发送决策
  windows  查询每个窗口此刻可办理的证照
  stuck    查询卡在哪一次实体取纸
  case     查询单个受理件状态与各厅兑付承诺
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from device_feed import load_messages
from hall import HallEngine


class FeedClient:
    """按游标拉取设备信封，并把发件写回回放服务的 outbox。"""

    def __init__(self, root: str, timeout: float = 5.0):
        self.root = root.rstrip("/")
        self.timeout = timeout

    def fetch(self, after: int, limit: int = 100):
        query = urlencode({"after": after, "limit": limit})
        with urlopen(f"{self.root}/events?{query}", timeout=self.timeout) as response:
            body = json.load(response)
        return body["events"], body["after"]

    def post(self, device: str, payload: dict) -> None:
        message = json.dumps({"device": device, "payload": payload},
                             ensure_ascii=False).encode("utf-8")
        request = Request(f"{self.root}/outbox", data=message, method="POST",
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=self.timeout) as response:
            if response.status != 202:
                raise RuntimeError(f"发件被拒，状态 {response.status}")

    def drain(self, engine: HallEngine, after: int = 0, max_polls: int | None = None,
              interval: float = 0.2) -> int:
        """持续拉取直到没有新消息，返回新的游标。"""
        polls = 0
        while max_polls is None or polls < max_polls:
            events, after = self.fetch(after)
            for event in events:
                engine.handle(event)
            for decision in engine.decisions:
                self.post(decision["channel"], {k: v for k, v in decision.items()
                                                if k != "channel"})
            engine.decisions.clear()
            if not events:
                break
            polls += 1
            if max_polls is None:
                sleep(interval)
        return after


def build_engine(site_path: str) -> HallEngine:
    site = json.loads(Path(site_path).read_text(encoding="utf-8"))
    return HallEngine(site)


def replay(trace: str, site_path: str, stop_after: int | None = None) -> HallEngine:
    engine = build_engine(site_path)
    messages = load_messages(trace)
    if stop_after is not None:
        messages = messages[:stop_after]
    engine.run(messages)
    return engine


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default="fixtures/site.json")
    parser.add_argument("--trace", default="fixtures/shift.ndjson")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("replay", help="离线回放整条班次")
    stop = sub.add_parser("replay-stop", help="回放至指定游标后输出快照")
    stop.add_argument("cursor", type=int)
    sub.add_parser("windows", help="查询各窗口可办证照")
    sub.add_parser("stuck", help="查询卡住的实体取纸")
    case_cmd = sub.add_parser("case", help="查询受理件状态与兑付承诺")
    case_cmd.add_argument("case_id")
    watch = sub.add_parser("watch", help="轮询 HTTP 通道并回发决策")
    watch.add_argument("--url", default="http://127.0.0.1:9060")
    watch.add_argument("--polls", type=int, default=None, help="限制轮询次数（测试用）")
    args = parser.parse_args()

    if args.action == "watch":
        engine = build_engine(args.site)
        client = FeedClient(args.url)
        after = client.drain(engine, max_polls=args.polls)
        _print_json({"after": after, "report": engine.report()})
        return

    stop_after = args.cursor if args.action == "replay-stop" else None
    engine = replay(args.trace, args.site, stop_after=stop_after)

    if args.action in {"replay", "replay-stop"}:
        _print_json(engine.report())
    elif args.action == "windows":
        _print_json(engine.window_catalog())
    elif args.action == "stuck":
        _print_json(engine.stuck_retrievals())
    elif args.action == "case":
        if args.case_id not in engine.cases:
            raise SystemExit(f"受理件 {args.case_id} 不存在")
        _print_json({
            "case": engine._case_summary(engine.cases[args.case_id]),
            "promises": engine.promises(args.case_id),
        })


if __name__ == "__main__":
    main()
