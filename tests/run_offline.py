"""Run the script suites and hardening tests with an in-process Redis substitute."""
import asyncio
import os
import sys
import time
import unittest
from collections import deque
from unittest.mock import patch


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.expires = {}

    def get(self, key):
        if self.expires.get(key, float("inf")) <= time.monotonic():
            self.delete(key)
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and self.get(key) is not None:
            return False
        self.values[key] = value
        if ex is not None:
            self.expire(key, ex)
        return True

    def expire(self, key, seconds):
        self.expires[key] = time.monotonic() + seconds

    def delete(self, key):
        self.values.pop(key, None)
        self.expires.pop(key, None)

    def exists(self, key):
        return self.get(key) is not None

    def ttl(self, key):
        if self.get(key) is None:
            return -2
        exp = self.expires.get(key)
        if exp is None:
            return -1
        return max(0, int(exp - time.monotonic()))

    def llen(self, key):
        queue = self.get(key)
        return len(queue) if isinstance(queue, deque) else 0

    def incr(self, key):
        value = int(self.get(key) or 0) + 1
        self.values[key] = value
        return value

    def rpush(self, key, value):
        queue = self.get(key)
        if queue is None:
            queue = self.values[key] = deque()
        queue.append(value)

    def lpop(self, key):
        queue = self.get(key)
        return queue.popleft() if queue else None

    def pipeline(self, transaction=True):
        return self

    def execute(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def prohibit_external_access(event, args):
    if event == "open" and isinstance(args[0], (str, bytes)):
        if os.path.basename(os.fsdecode(args[0])).lower() == ".env":
            raise PermissionError("dotenv file access disabled for offline tests")
    if event == "socket.connect":
        raise PermissionError("network disabled for offline tests")


def main():
    # Windows creates the event loop's local wakeup socket during initialization.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    sys.addaudithook(prohibit_external_access)
    prefixes = ("DC_", "LLM_", "FEISHU_", "BITABLE_", "POSTGRES_", "REDIS_", "MAX_AUTO_")
    for key in tuple(os.environ):
        if key.startswith(prefixes):
            os.environ.pop(key)

    with patch("dotenv.load_dotenv", return_value=False):
        from server.redis_client import redis_client
        from tests import (eval_devcompanion, eval_metrics, test_client_onboarding, test_data_sentinel,
                           test_feishu_polish, test_hardening, test_round2_perf_compat, test_run_monitor,
                           test_server_ops, test_stage4_unit, test_stage5_unit, test_web_admin)

        with patch.object(redis_client, "client", MemoryRedis()):
            results = [suite.main() for suite in (test_stage4_unit, test_stage5_unit, eval_devcompanion, eval_metrics)]
            suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromModule(module)
                                       for module in (test_hardening, test_run_monitor, test_data_sentinel,
                                                      test_client_onboarding, test_server_ops,
                                                      test_round2_perf_compat, test_web_admin,
                                                      test_feishu_polish))
            results.append(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
    loop.run_until_complete(loop.shutdown_asyncgens())
    loop.close()
    return int(any(results))


if __name__ == "__main__":
    sys.exit(main())
