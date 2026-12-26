# -*- coding: utf-8 -*-
"""从 MKV 自带的索引(Cues)里读出每条字幕轨**整部片**的出现时刻。

封装时字幕的每个块通常都进索引,所以只要读文件头和索引(几十到一两千 KB,经挂载约 3 秒)就够,
不用读几 GB 的正片。没有这份索引的文件返回空表,由调用方改用 ffmpeg 整轨抽取。
"""
import io

SEEKHEAD, INFO, TRACKS, CUES, CLUSTER = 0x114D9B74, 0x1549A966, 0x1654AE6B, 0x1C53BB6B, 0x1F43B675
MAX_CUES = 32 << 20


class Bad(Exception):
    pass


def _vint(b, i, keep_marker):
    if i >= len(b):
        raise Bad("数据不够")
    first, n, mask = b[i], 1, 0x80
    while n <= 8 and not first & mask:
        n, mask = n + 1, mask >> 1
    if n > 8 or i + n > len(b):
        raise Bad("数据不够")
    v = first if keep_marker else first & (mask - 1)
    for k in range(1, n):
        v = v << 8 | b[i + k]
    return v, i + n


def _elements(b, i, end):
    """(元素号, 内容起点, 内容长度);遇到被截断的数据就停。"""
    while i < end:
        try:
            eid, j = _vint(b, i, True)
            size, j = _vint(b, j, False)
        except Bad:
            return
        yield eid, j, size
        i = j + size


def _children(b, i, size):
    return dict((e, b[j:j + n]) for e, j, n in _elements(b, i, min(i + size, len(b))))


def _uint(raw):
    return int.from_bytes(raw, "big")


def _read(f, pos, n):
    f.seek(pos)
    out = b""
    while len(out) < n:
        x = f.read(n - len(out))
        if not x:
            break
        out += x
    return out


def _body(f, pos, want):
    """读 pos 处的顶层元素,号码不对就算没有。"""
    head = _read(f, pos, 16)
    eid, j = _vint(head, 0, True)
    size, j = _vint(head, j, False)
    if eid != want or size > MAX_CUES:
        raise Bad("位置不对")
    return _read(f, pos + j, size)


def subtitle_times(path):
    """{轨道序号: {"codec", "lang", "name", "forced", "times"}},序号与 ffmpeg / Plex 的 index 一致。

    times 是秒,升序。图形字幕的"出现"和"擦除"各有一个块:索引带时长的只取出现那一半;
    不带时长的两种都留着(exact=False),擦除时刻对匹配来说只是均匀的噪声。
    """
    with io.open(path, "rb", buffering=0) as f:
        head = _read(f, 0, 256 << 10)
        if head[:4] != b"\x1aE\xdf\xa3":
            return {}
        try:
            n, i = _vint(head, 4, False)
            eid, i = _vint(head, i + n, True)
            _, base = _vint(head, i, False)
            pos, todo, got = {}, [], {}
            for eid, j, size in _elements(head, base, len(head)):
                if eid == CLUSTER:
                    break
                if eid == SEEKHEAD:
                    todo.append(head[j:j + size])
                elif eid in (INFO, TRACKS) and j + size <= len(head):
                    got[eid] = head[j:j + size]
            for _ in range(4):                       # 目录可以再指向另一个目录
                if not todo:
                    break
                b = todo.pop()
                for e, j, size in _elements(b, 0, len(b)):
                    d = _children(b, j, size) if e == 0x4DBB else {}
                    if 0x53AB in d and 0x53AC in d:
                        k, p = _uint(d[0x53AB]), base + _uint(d[0x53AC])
                        if k == SEEKHEAD and p > base + len(head):
                            todo.append(_body(f, p, SEEKHEAD))
                        pos[k] = p
            for k in (INFO, TRACKS):
                if k not in got and k in pos:
                    got[k] = _body(f, pos[k], k)
            if CUES not in pos or TRACKS not in got:
                return {}
            cues = _body(f, pos[CUES], CUES)
        except Bad:
            return {}
    scale = 1000000
    for e, j, size in _elements(got.get(INFO, b""), 0, len(got.get(INFO, b""))):
        if e == 0x2AD7B1:
            scale = _uint(got[INFO][j:j + size])
    out, by_number, b = {}, {}, got[TRACKS]
    index = 0
    for e, j, size in _elements(b, 0, len(b)):
        if e != 0xAE:
            continue
        d = _children(b, j, size)
        if _uint(d.get(0x83, b"")) == 17:
            text = lambda k, default="": d.get(k, default.encode()).rstrip(b"\0").decode("utf-8", "replace")
            out[index] = {"codec": text(0x86), "lang": text(0x22B59C, "eng"), "name": text(0x536E),
                          "forced": bool(_uint(d.get(0x55AA, b""))), "times": [], "exact": True}
            by_number[_uint(d.get(0xD7, b""))] = (index, [], [])
        index += 1
    for e, j, size in _elements(cues, 0, len(cues)):
        if e != 0xBB:
            continue
        t = None
        for e2, k, n2 in _elements(cues, j, j + size):
            if e2 == 0xB3:
                t = _uint(cues[k:k + n2]) * scale / 1e9
            elif e2 == 0xB7 and t is not None:
                d = _children(cues, k, n2)
                rec = by_number.get(_uint(d.get(0xF7, b"")))
                if rec:
                    rec[1].append(t)
                    if 0xB2 in d:
                        rec[2].append(t)
    for index, every, timed in by_number.values():
        tr = out[index]
        tr["times"] = sorted(every)
        if tr["codec"] == "S_HDMV/PGS":
            tr["exact"] = len(timed) * 3 >= len(every) > 0
            if tr["exact"]:
                tr["times"] = sorted(timed)
    return out
