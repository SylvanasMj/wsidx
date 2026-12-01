"""Read incoming edges using one published generation and its byte offsets."""

import json
import os


from wsidx_core.contracts import EDGE_FILE, OFFSET_FILE, OFFSET_SCHEMA
from wsidx_core.generation_store import is_sqlite_index


def scan_edges(index_dir):
    if is_sqlite_index(index_dir):
        yield from index_dir.edges()
        return
    path = os.path.join(index_dir, EDGE_FILE)
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8-sig") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


class IncomingEdgeIndex:
    """Reuse open edge bytes and a single offset table across target lookups."""

    def __init__(self, index_dir, stream, *, expected_rows=None, validate_ranges=False):
        with open(os.path.join(index_dir, OFFSET_FILE), encoding="utf-8-sig") as sidecar:
            index = json.load(sidecar)
        size = os.fstat(stream.fileno()).st_size
        if not isinstance(index, dict) or index.get("bytes") != size:
            raise ValueError("边索引记录的文件大小不匹配")
        if index.get("schema") != OFFSET_SCHEMA:
            raise ValueError("边索引格式不支持")
        if expected_rows is not None and index.get("lines") != expected_rows:
            raise ValueError("边索引记录的行数与代际元数据不匹配")
        ranges = index.get("ranges")
        if not isinstance(ranges, dict):
            raise ValueError("边索引缺少有效区间")
        if validate_ranges:
            previous_end = 0
            for start, end in ranges.values():
                if type(start) is not int or type(end) is not int or start != previous_end or end <= start:
                    raise ValueError("边索引区间不连续")
                previous_end = end
            if previous_end != size:
                raise ValueError("边索引区间没有覆盖边文件")
        self.stream = stream
        self.ranges = ranges
        self.size = size
        self.targets_read = 0
        self.edges_read = 0
        self.edge_bytes_read = 0

    def for_target(self, target):
        self.targets_read += 1
        bounds = self.ranges.get(target)
        if bounds is None:
            return []
        start, end = bounds
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= self.size:
            raise ValueError("边索引区间超出文件大小")
        self.stream.seek(start)
        raw = self.stream.read(end - start)
        if len(raw) != end - start:
            raise ValueError("边文件在查询时缩短")
        edges = [json.loads(line) for line in raw.decode("utf-8-sig").split("\n") if line.strip()]
        if not edges or any(not isinstance(edge, dict) or edge.get("to") != target for edge in edges):
            raise ValueError("边索引区间与目标不匹配")
        self.edges_read += len(edges)
        self.edge_bytes_read += len(raw)
        return edges
