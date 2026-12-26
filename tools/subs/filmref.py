# -*- coding: utf-8 -*-
"""这部片里台词什么时候出现(判断外挂字幕对不对得上的真值),以及各条外挂字幕的判定记录。

真值有两个来源,按顺序用:
  1. 片源自带字幕轨的时刻,从 MKV 索引里读,几秒钟;
  2. 没有这样的轨(或索引里没写):解出音轨,取**每次开口说话**的时刻。要读完整个文件,几十秒到
     几分钟,所以存下来。12-25 拿 13 部两样都有的片子比过,算出的偏移中位相差不超过 0.31 秒。
     **人声只能证明对得上,不能证明对不上**:配音版的说话时间跟原片台词本来就不一致。《突如其来》的
     片源是博彩网站换过配音的,五种语言的字幕彼此完全一致、跟画面也对得上,跟人声却毫无关系。

fix_subs / fetch_subs / align_subs 都从这里拿真值、查记录。全部跑在宿主机上(要读挂载盘)。
"""
import hashlib
import io
import json
import os
import re
import subprocess
import time

import mkvindex
import subsync

BASE = "/volume1/docker/pd_zurg"
STATE = os.environ.get("SUBS_STATE", BASE + "/config/align_state.json")
CACHE = os.environ.get("SUBS_REF_CACHE", BASE + "/cache/subref")
COPIES = os.environ.get("SUBS_COPIES", BASE + "/log/replaced_subs")
PLEX_PREFIX, HOST_PREFIX = "/rclone/pd_zurg/", BASE + "/mnt/pd_zurg/"
DOCKER = "/usr/local/bin/docker"      # 解音轨用容器里的 ffmpeg:群晖自带的那个不能解 AAC / AC3 / DTS
IN_CONTAINER = "/data/pd_zurg/"
VERSION = 2              # 判定办法换代就加一,旧记录自动作废

MAX_TRACKS = 4
# 人声起点:音量比附近的安静水平高 LOUD 分贝、之前至少安静 QUIET 秒
TICK, LOUD, QUIET, FLOOR, AROUND = 0.05, 14.0, 0.2, -60.0, 30.0
_seen = {}


def host_path(plex_file):
    return HOST_PREFIX + plex_file[len(PLEX_PREFIX):] if plex_file.startswith(PLEX_PREFIX) else plex_file


def readable(path):
    """真读一点才算数:挂载盘上,云端已经没了的文件照样 stat 得到,只有读的时候才报错。"""
    try:
        with io.open(path, "rb") as f:
            return len(f.read(65536)) > 0
    except (IOError, OSError):
        return False


def tracks(plex_file, log=None):
    """[(来源, 时刻)],可信的在前。来源是轨道序号,或 "人声"。文件不在、读不出时返回 []。"""
    path = host_path(plex_file or "")
    if path not in _seen:
        _seen[path] = _tracks(plex_file, path, log) if os.path.exists(path) else []
    return _seen[path]


def _tracks(plex_file, path, log):
    try:
        out = pick(mkvindex.subtitle_times(path))
    except (IOError, OSError) as e:
        if log:
            log("WARN", "读不出片源(%s):%s" % (e, os.path.basename(path)[:60]))
        return []
    return out or _spoken(plex_file, path, log)


def _spoken(plex_file, path, log):
    times = speech(plex_file, path, log)
    return [("人声", times)] if len(times) >= subsync.MIN_CUES else []


def judge(plex_file, times, log=None, confirm=False):
    """这份字幕(出现时刻 times)跟这部片对不对得上。

    自带的轨只标外语片段、当不了真值时改听人声。confirm:判"不是这部片"之前也听一遍人声 ——
    自带的轨自己就错位的情况要排除掉,因为这个结论会让人把字幕换掉。"""
    v = subsync.judge(times, tracks(plex_file, log))
    path = host_path(plex_file or "")
    if v.track != "人声" and len(times) >= subsync.MIN_CUES and os.path.exists(path) \
            and (v.state == "unknown" or (confirm and v.state == "wrong")):
        w = subsync.judge(times, _spoken(plex_file, path, log))
        if w.state in ("ok", "fix") or v.state == "unknown":
            v = w
    if v.track == "人声" and v.state == "wrong":
        v.state = "unknown"
    return v


def voice_only(found):
    """真值只有人声:候选都对不上时不能一概否掉,要退回旧办法。"""
    return bool(found) and all(source == "人声" for source, _ in found)


def pick(found):
    """从索引里挑能当真值的轨:条数够的,英文优先(台词最全),文本优先,时刻精确的优先。"""
    size = lambda t: len(t["times"]) / (1.0 if t["exact"] else 2.0)
    full = [(i, t) for i, t in found.items() if len(t["times"]) >= subsync.MIN_CUES]
    if not full:
        return []
    top = max(size(t) for _, t in full)
    full = [(i, t) for i, t in full if size(t) >= subsync.FULL * top]
    full.sort(key=lambda x: (not x[1]["lang"].startswith("en"), not x[1]["codec"].startswith("S_TEXT"),
                             not x[1]["exact"], x[0]))
    return [(i, t["times"]) for i, t in full[:MAX_TRACKS]]


def speech(plex_file, path, log=None):
    """每次开口说话的时刻。结果按路径和大小存在 CACHE 里。"""
    key = hashlib.md5(("%s|%d" % (path, os.path.getsize(path))).encode("utf-8")).hexdigest()
    saved = os.path.join(CACHE, key + ".json")
    if os.path.exists(saved):
        return json.load(io.open(saved))
    t0 = time.time()
    inside = IN_CONTAINER + plex_file[len(PLEX_PREFIX):] if plex_file.startswith(PLEX_PREFIX) else plex_file
    times, err = [], ""
    # 5.1 的台词在中置声道,单取它最干净;没有中置或中置是空的,就用全部声道混起来的
    for only_centre in (True, False):
        data, err = _loudness(inside, only_centre)
        times = onsets(data)
        if len(times) >= subsync.MIN_CUES:
            break
    if log:
        log("REF", "没有自带字幕轨可用,改按人声核对:%.0f 秒解完音轨,开口 %d 次%s:%s"
            % (time.time() - t0, len(times), "(%s)" % err if err and not times else "", os.path.basename(path)[:60]))
    if times:
        if not os.path.isdir(CACHE):
            os.makedirs(CACHE)
        with io.open(saved, "w") as f:
            f.write(u"%s" % json.dumps(times))
    return times


def _loudness(inside, only_centre):
    """[(秒, 分贝)],每 TICK 秒一个,只看人声频段。返回 (数据, 出错信息)。"""
    chain = ("pan=mono|c0=FC," if only_centre else "") + (
        "aresample=8000,highpass=f=200,lowpass=f=3400,asetnsamples=n=%d:p=0,astats=metadata=1:reset=1,"
        "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-" % int(8000 * TICK))
    cmd = [DOCKER, "exec", "pd_zurg", "nice", "-n", "10", "ffmpeg", "-nostdin", "-v", "error", "-vn", "-sn",
           "-i", inside, "-map", "0:a:0", "-af", chain, "-ac", "1", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3000)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], str(e)[:160]
    return parse_loudness(p.stdout.decode("utf-8", "replace")), " ".join(p.stderr.decode("utf-8", "replace").split())[-160:]


def parse_loudness(text):
    out, t = [], None
    for m in re.finditer(r"pts_time:([\d.]+)|RMS_level=(\S+)", text):
        if m.group(1):
            t = float(m.group(1))
        elif t is not None:
            try:
                out.append((t, max(-90.0, float(m.group(2)))))
            except ValueError:
                out.append((t, -90.0))
            t = None
    return out


def onsets(data):
    """从音量曲线里找开口的时刻。安静水平取前后 AROUND 秒里最安静的那两成,配乐响的地方会跟着抬高。"""
    if not data:
        return []
    level = [v for _, v in data]
    k, step = int(AROUND / TICK), int(5 / TICK)
    calm = []
    for i in range(0, len(level), step):
        near = sorted(level[max(0, i - k):i + k])
        calm.append(max(FLOOR, near[len(near) // 5]))
    out, still = [], 0
    for i, (t, v) in enumerate(data):
        if v > calm[i // step] + LOUD:
            if still * TICK >= QUIET:
                out.append(t)
            still = 0
        else:
            still += 1
    return out


def load_state():
    try:
        return json.load(io.open(STATE, encoding="utf-8"))
    except Exception:
        return {}


def remember(stream_id, result, gain=None):
    """记下一条外挂字幕的判定。每次都重读再写:几个脚本先后都会写它。"""
    st = load_state()
    rec = {"v": VERSION, "result": result}
    if gain is not None:
        rec["gain"] = round(gain, 2)
    st[str(stream_id)] = rec
    tmp = STATE + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(u"%s" % json.dumps(st, ensure_ascii=False, indent=0, sort_keys=True))
    os.rename(tmp, STATE)


def recall(stream_id, state=None):
    rec = (load_state() if state is None else state).get(str(stream_id)) or {}
    return rec.get("result") if rec.get("v") == VERSION else None


def keep_copy(rk, stream, text):
    """换掉或删掉一条外挂字幕之前存一份原文。存不下来就抛错,调用方不许继续删。"""
    folder = os.path.join(COPIES, time.strftime("%Y%m%d"))
    if not os.path.isdir(folder):
        os.makedirs(folder)
    name = re.sub(r"[^\w.\-]+", "_", str(stream.get("title") or "untitled"))[:80]
    path = os.path.join(folder, "rk%s.stream%s.%s.%s" % (rk, stream.get("id"), name, stream.get("codec") or "srt"))
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return path
