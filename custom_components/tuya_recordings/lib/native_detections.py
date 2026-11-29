"""Join native event history to SD ranges without replacing recording boundaries."""

from bisect import bisect_left, bisect_right


def merge_detection_rows(recordings, events):
    rows = [dict(row) for row in recordings]
    ordered = sorted((row["start_time"], row["end_time"], index) for index, row in enumerate(rows))
    starts = [start for start, _, _ in ordered]
    prefix_ends = []
    for _, end, _ in ordered:
        prefix_ends.append(max(end, prefix_ends[-1] if prefix_ends else end))
    points = []
    for event in events:
        if event.get("cameraEvents"):
            points.extend(event["cameraEvents"])
        else:
            types = event.get("event_types") or ([event["event_type"]] if event.get("event_type", 0) > 0 else [])
            if types:
                points.append({"time": event["start_time"], "endTime": event["end_time"], "eventTypes": types})
    matched = {index: list(row.get("cameraEvents", [])) for index, row in enumerate(rows)}
    for point in points:
        types = sorted(set(value for value in point["eventTypes"] if value > 0))
        if not types:
            continue
        start = point["time"]
        end = point.get("endTime")
        index = (bisect_left(starts, end) if end is not None else bisect_right(starts, start)) - 1
        # Prefix maxima keep sparse long recording days from becoming an
        # all-events x all-recordings scan, including overlapping SD ranges.
        while index >= 0 and prefix_ends[index] > start:
            clip_start, clip_end, original = ordered[index]
            if clip_end > start and (end is None or clip_start < end):
                item = {"time": max(start, clip_start), "eventTypes": types}
                if end is not None:
                    item["endTime"] = min(end, clip_end)
                matched[original].append(item)
            index -= 1
    for index, row in enumerate(rows):
        unique = {(item["time"], item.get("endTime"), tuple(item["eventTypes"])): item for item in matched[index]}
        row["cameraEvents"] = sorted(unique.values(), key=lambda item: item["time"])
        row["event_catalog_status"] = "received"
    return rows
