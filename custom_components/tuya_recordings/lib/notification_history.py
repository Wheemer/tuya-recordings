"""Read explicit person-notification times from the APK message history."""

import json
import threading
from functools import lru_cache
from time import monotonic

from .native_gateway import NativeGatewayError


def person_history(call):
    lock = threading.Lock()

    @lru_cache(maxsize=64)
    def fetch(device, start, end, bucket):
        del bucket
        timestamps = set()
        for offset in range(0, 500, 100):
            body = dict(msgSrcId=device, startTime=start, endTime=end, msgType=4,
                        msgCodes=["ipc_human"], limit=100, offset=offset,
                        keepOrig=True, markAsRead=False)
            result = call("thing.m.msg.list.by.json", "2.0", {"json": json.dumps(body)}, {})
            rows = result.get("datas") if isinstance(result, dict) else None
            if isinstance(rows, str):
                rows = json.loads(rows)
            if not isinstance(rows, list):
                break
            for row in rows:
                if not isinstance(row, dict) or row.get("msgSrcId") != device or row.get("msgCode") != "ipc_human":
                    continue
                stamp = row.get("time")
                if type(stamp) is int and start <= stamp < end:
                    timestamps.add(stamp)
            if len(rows) < 100:
                break
        return tuple(sorted(timestamps))

    def query(device, start, end):
        with lock:
            try:
                return fetch(device, start, end, int(monotonic() // 300))
            except (NativeGatewayError, ValueError):
                return ()

    return query
