"""R19b 手工验收用的短时通用进程，不依赖训练框架。"""

from __future__ import annotations

import argparse
import time


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=int, default=30)
    parser.add_argument("--exit-code", type=int, default=0)
    args = parser.parse_args()
    for second in range(max(args.duration, 0)):
        print(f"observer-fixture second={second + 1}", flush=True)
        time.sleep(1)
    return args.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
