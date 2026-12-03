"""Read explicit person-notification times from the APK message history."""

import json
import threading


class PersonHistoryIncomplete(ValueError):
    def __init__(self, timestamps: tuple[int, ...], next_offset: int) -> None:
        super().__init__("Person notification history exceeds the page limit")
        self.timestamps = timestamps
        self.next_offset = next_offset


def person_history(call):
    lock = threading.Lock()

    def fetch(device, start, end, first_offset):
        timestamps = set()
        for offset in range(first_offset, first_offset + 500, 100):
            body = dict(msgSrcId=device, startTime=start, endTime=end, msgType=4,
                        msgCodes=["ipc_human"], limit=100, offset=offset,
                        keepOrig=True, markAsRead=False)
            result = call("thing.m.msg.list.by.json", "2.0", {"json": json.dumps(body)}, {})
            rows = result.get("datas") if isinstance(result, dict) else None
            if isinstance(rows, str):
                rows = json.loads(rows)
            if not isinstance(rows, list):
                raise ValueError("Invalid person notification history")
            for row in rows:
                if not isinstance(row, dict) or row.get("msgSrcId") != device or row.get("msgCode") != "ipc_human":
                    continue
                stamp = row.get("time")
                if type(stamp) is int and start <= stamp < end:
                    timestamps.add(stamp)
            if len(rows) < 100:
                break
        else:
            raise PersonHistoryIncomplete(tuple(sorted(timestamps)), first_offset + 500)
        return tuple(sorted(timestamps))

    def query(device, start, end, offset=0):
        with lock:
            return fetch(device, start, end, offset)

    return query
