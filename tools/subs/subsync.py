# -*- coding: utf-8 -*-
"""字幕和这部片对不对得上、该怎么校正 —— 全流程只在这里判。

做法:拿**整部片**每句台词出现的时刻当真值(filmref 提供,不抽样),求一个
「帧率比 + 若干段偏移」的映射,让外挂字幕的出现时刻尽量落在真值上。偏移可以分段,因为
换母版、胶片换卷、删减版都会在片中某处跳一下;段数由跳变代价压住,不会去迎合噪声。

合格与否看命中率比随机高多少(gain),随机水平由**同一份字幕故意挪开**之后的命中率量出来,
所以字幕密不密、参照轨多不多都不影响判据。
"""
import bisect
import heapq
import math
import re

NTSC = 24000 / 1001.0
RATES = (1.0, 24 / NTSC, NTSC / 24, 25 / 24.0, 24 / 25.0, 25 / NTSC, NTSC / 25)
MAX_SHIFT = 120.0        # 搜索范围 ±秒
WIDE_SHIFT = 1800.0      # 常规范围对不上时再试的大范围:《美国往事》加长版到片尾累计多出 20 多分钟
STEP = 0.1               # 偏移的格子
BLOCK = 30               # 每多少条字幕投一次票
PEAKS = 6                # 每一块留几个候选偏移
JUMP = 16.0              # 偏移跳一次的代价(对数似然)。候选偏移约 2400 个,纯凑巧值 ln 2400 ≈ 8
DRIFT = 3.0              # 挪到相邻格子的代价
HIT = 0.4                # 真对得上时,至少该有这个比例的字幕能配上(断句习惯不同,到不了 1)
NEAR = 0.3               # 两边相差不超过这么多秒算同时出现
MIN_CUES = 40
FULL = 0.4               # 参照轨的条数不到字幕的四成,就不是整部片的台词
SURE = 10.0              # 净证据(对数似然,已扣掉每段偏移的代价)要到这个数才算对得上。片库实测:乱配 260 对最高 -8,真配对最低 +20
PASS = 0.12              # 同时吻合度不能低于这个数:再显著,只对上一成也没法看
GOOD = 0.5               # 到这个数就不必再试别的参照轨和更大的范围
FELT = 0.35              # 偏差小于这么多秒看不出来,不动
CONTROL = (-29.0, -23.0, -17.0, -11.0, 11.0, 17.0, 23.0, 29.0)   # 量随机水平时挪开的秒数


def moments(times, apart=0.4):
    """真正的"出现时刻":双语分两行、特效逐帧拆开的,都只算一次,免得一句话投几十票。"""
    out = []
    for t in sorted(times):
        if not out or t - out[-1] >= apart:
            out.append(t)
    return out


def _count_near(times, ref, w=NEAR):
    n = 0
    for t in times:
        i = bisect.bisect_left(ref, t - w)
        n += i < len(ref) and ref[i] <= t + w
    return n


def score(times, ref):
    """(吻合度, 显著性)。吻合度 = 命中率比随机高出多少,0 跟随机一样,1 条条都对上;
    显著性 = 命中数比随机高多少倍标准差。"""
    times, ref = moments(times), moments(ref)
    n = len(times)
    if not n or not ref:
        return 0.0, 0.0
    hit = _count_near(times, ref) / float(n)
    base = sum(_count_near([t + c for t in times], ref) for c in CONTROL) / float(len(CONTROL) * n)
    base = min(max(base, 0.5 / n), 0.99)
    return max(0.0, (hit - base) / (1 - base)), (hit - base) / math.sqrt(base * (1 - base) / n)


def _votes(block, ref, n, reach):
    """每个偏移格子上,这一块的对数似然:配上的条数 × 每配上一条值多少(越不像凑巧越值钱)。"""
    v = [0] * (2 * n + 4)
    for t in block:
        lo, hi = bisect.bisect_left(ref, t - reach), bisect.bisect_right(ref, t + reach)
        z = n + 1.5 - t / STEP
        for r in ref[lo:hi]:
            v[int(r / STEP + z)] += 1
    v = [a + b + c for a, b, c in zip(v, v[1:], v[2:])]
    w = _worth(sum(v) / float(len(v) * len(block)))
    return [x * w for x in v[:2 * n + 1]]


def _worth(chance):
    """随机配上的概率是 chance 时,配上一条比没配上多出多少对数似然。"""
    chance = min(max(chance, 0.005), 0.35)
    return math.log(HIT * (1 - chance) / ((1 - HIT) * chance))


def _path(blocks, ref, reach):
    """各块的偏移(动态规划),返回 (总分, [每块的偏移秒数])。

    只在"至少在某一块里票数排前几"的格子之间选,真偏移必在其中,比搜全部格子快几十倍。"""
    n = int(round(reach / STEP))
    votes = [_votes(b, ref, n, reach) for b in blocks]
    grid = set()
    for v in votes:
        grid.update(heapq.nlargest(PEAKS, range(len(v)), key=v.__getitem__))
    grid = sorted(grid)
    size = len(grid)
    score, back = [0.0] * size, []
    for v in votes:
        top = max(range(size), key=score.__getitem__)
        jump = score[top] - JUMP
        new, bk = [], []
        for k in range(size):
            s, p = score[k], k
            for q in (k - 1, k + 1):                 # 挪一格几乎不算跳,只是格子没对齐
                if 0 <= q < size and abs(grid[q] - grid[k]) == 1 and score[q] - DRIFT > s:
                    s, p = score[q] - DRIFT, q
            if jump > s:
                s, p = jump, top
            new.append(s + v[grid[k]])
            bk.append(p)
        score = new
        back.append(bk)
    k = max(range(size), key=score.__getitem__)
    total, out = score[k], []
    for bk in reversed(back):
        out.append((grid[k] - n) * STEP)
        k = bk[k]
    return total, out[::-1]


def _centre(times, ref, around, w):
    """把偏移从格子精度提到毫秒级:取最近配对时差的中位数。"""
    d = []
    for t in times:
        x = t + around
        i = bisect.bisect_left(ref, x)
        c = [ref[j] - t for j in (i - 1, i) if 0 <= j < len(ref) and abs(ref[j] - x) <= w]
        if c:
            d.append(min(c, key=lambda y: abs(y - around)))
    d.sort()
    return d[len(d) // 2] if d else around


def _toll(jump):
    """片中跳一次的代价。跳得越远越少见,要的证据越多:结尾十来条凑巧能对上 118 秒之外(《谍影重重2》)。"""
    return JUMP + 3.0 * math.log(1.0 + abs(jump))


def _join(segs, s, ref):
    """并掉最不值得分开的相邻两段。"""
    tight = lambda a, b, o: _count_near([t + o for t in s[a:b]], ref, NEAR / 2)
    best = None
    for k, (a, b) in enumerate(zip(segs, segs[1:])):
        o = _centre(s[a[0]:b[1]], ref, a[2] if a[1] - a[0] >= b[1] - b[0] else b[2], NEAR)
        lost = tight(a[0], a[1], a[2]) + tight(b[0], b[1], b[2]) - tight(a[0], b[1], o)
        if best is None or lost < best[0]:
            best = (lost, k, o)
    _, k, o = best
    return segs[:k] + [[segs[k][0], segs[k + 1][1], o]] + segs[k + 2:]


class Fit(object):
    """映射:新时间 = 旧时间 × rate + 所在段的偏移。cuts 是各段起点(旧时间 × rate 之后的秒数)。"""

    def __init__(self, rate, cuts, offsets, before):
        self.rate, self.cuts, self.offsets = rate, cuts, offsets
        self.before, self.gain, self.sure = before, 0.0, 0.0

    def segment_at(self, t):
        return bisect.bisect_right(self.cuts, t * self.rate) - 1

    def __call__(self, t):
        return t * self.rate + self.offsets[self.segment_at(t)]

    def passes(self):
        return self.sure >= SURE and self.gain >= PASS

    def worst_move(self, times):
        return max(abs(self(t) - t) for t in times)


def fit(sub, ref):
    """求 sub 到 ref 的映射。条数太少返回 None。"""
    sub, ref = moments(sub), moments(ref)
    if len(sub) < MIN_CUES or len(ref) < MIN_CUES:
        return None
    tried = sorted((_search(sub, ref, rate, MAX_SHIFT) for rate in RATES), key=lambda x: -x[0])
    f = _refine(sub, ref, *tried[0][1:])
    if f.gain < GOOD:
        wide = max((_search(sub, ref, x[1], WIDE_SHIFT) for x in tried[:3]), key=lambda x: x[0])
        w = _refine(sub, ref, *wide[1:])
        if w.sure > f.sure + JUMP:                   # 范围越大越容易凑巧,要明显更好才换
            f = w
    return f


def _search(sub, ref, rate, reach):
    s = [t * rate for t in sub]
    blocks = [s[i:i + BLOCK] for i in range(0, len(s), BLOCK)]
    if len(blocks) > 1 and len(blocks[-1]) < BLOCK // 2:
        tail = blocks.pop()
        blocks[-1] = blocks[-1] + tail
    total, path = _path(blocks, ref, reach)
    return total - (0 if rate == 1.0 else JUMP), rate, s, blocks, path      # 没有明显更好就当帧率相同


def _refine(sub, ref, rate, s, blocks, path):
    segs = []                                       # [起始条, 结束条, 偏移]
    i = 0
    for b, o in zip(blocks, path):
        if segs and abs(segs[-1][2] - o) <= STEP * 1.5:
            segs[-1][1] = i + len(b)
        else:
            segs.append([i, i + len(b), o])
        i += len(b)
    for seg in segs:
        seg[2] = _centre(s[seg[0]:seg[1]], ref, seg[2], NEAR)
    k = 1
    while k < len(segs):                            # 块边界不是真正的跳变处,逐条找最合适的切点
        a, b = segs[k - 1], segs[k]
        lo, hi = max(a[0], a[1] - 2 * BLOCK), min(b[1], b[0] + 2 * BLOCK)
        okl = [_count_near([t + a[2]], ref, NEAR / 2) for t in s[lo:hi]]
        okr = [_count_near([t + b[2]], ref, NEAR / 2) for t in s[lo:hi]]
        run = sum(okr)
        top, at = (run, 0), 0
        for j in range(len(okl)):
            run += okl[j] - okr[j]
            gap = s[lo + j + 1] - s[lo + j] if lo + j + 1 < len(s) else 0
            if (run, gap) > top:
                top, at = (run, gap), j + 1
        a[1] = b[0] = lo + at
        if a[1] <= a[0]:
            segs.pop(k - 1)
        elif b[0] >= b[1]:
            segs.pop(k)
        else:
            k += 1
        k = max(k, 1)
    for seg in segs:
        seg[2] = _centre(s[seg[0]:seg[1]], ref, seg[2], NEAR)
    before, best = score(sub, ref)[0], None
    while True:                                     # 从最细的分法一路并到一段,留净证据最多的那种
        f = Fit(rate, [float("-inf")] + [(s[g[0] - 1] + s[g[0]]) / 2 for g in segs[1:]], [g[2] for g in segs], before)
        f.gain, z = score([f(t) for t in sub], ref)
        f.sure = (max(z, 0.0) ** 2 / 2 - JUMP * (1 + (rate != 1.0))
                  - sum(_toll(b - a) for a, b in zip(f.offsets, f.offsets[1:])))
        if best is None or f.sure > best.sure:
            best = f
        if len(segs) == 1:
            return best
        segs = _join(segs, s, ref)


TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})([,.])(\d{1,3})")


def _seconds(m):
    h, mi, sec, _, frac = m.groups()
    return int(h) * 3600 + int(mi) * 60 + int(sec) + int(frac.ljust(3, "0")) / 1000.0


def _cue_line(line):
    return "-->" in line or line.lstrip().lower().startswith("dialogue")


def cue_starts(text):
    """每条字幕的出现时刻(秒)。只用起始:结束时刻各家习惯差很多,起始由台词何时说出决定。"""
    out = []
    for line in text.splitlines():
        m = TIME.search(line) if _cue_line(line) else None
        if m:
            out.append(_seconds(m))
    return sorted(out)


def _stamp(t, m):
    """按原来的位数和分隔符写回去;先按输出精度取整再拆,免得出现 60 秒。"""
    h, _, _, sep, frac = m.groups()
    scale = 10 ** len(frac)
    total = int(round(max(0.0, t) * scale))
    whole = total // scale
    return "%s:%02d:%02d%s%s" % (str(whole // 3600).rjust(len(h), "0"), whole // 60 % 60, whole % 60,
                                 sep, str(total % scale).rjust(len(frac), "0"))


def rewrite(text, f):
    """按映射改写时间,别的一个字都不动。返回 (新文本, 去掉的条数)。

    起止用同一段偏移,免得正好跨在切点上的那条变成先结束后开始。这部片里没有的镜头
    (字幕是更长的剪辑版)对应的字幕会落到下一段之后去,留着就和下一段的台词叠在一起,去掉。"""
    begin = {}                                       # 每段第一条改写后的时刻
    lines = text.splitlines(True)
    for line in lines:
        m = TIME.search(line) if _cue_line(line) else None
        if m:
            t = _seconds(m)
            k = f.segment_at(t)
            begin[k] = min(begin.get(k, 1e9), f(t))
    out, dropped, skip = [], 0, False
    for line in lines:
        m = TIME.search(line) if _cue_line(line) else None
        if m:
            t = _seconds(m)
            k = f.segment_at(t)
            skip = any(f(t) > begin[j] + 1.0 for j in begin if j > k)
            dropped += skip
            if skip and "-->" in line and out and out[-1].strip().isdigit():
                out.pop()                            # srt 的序号行已经写出去了,收回来
            if not skip:
                line = TIME.sub(lambda x: _stamp(_seconds(x) * f.rate + f.offsets[k], x), line, count=2)
        if skip and line.lstrip().lower().startswith("dialogue"):
            continue
        if skip and not line.lstrip().lower().startswith("dialogue"):
            if m or line.strip():
                continue                             # srt 的时间行和正文,到空行为止
            skip = False
        out.append(line)
    return "".join(out), dropped


class Verdict(object):
    """state: ok 本来就对 / fix 按 fit 改写就对 / wrong 不是这部片(或这个剪辑版)的 / unknown 没法断定"""

    def __init__(self, state, fit_=None, track=None):
        self.state, self.fit, self.track = state, fit_, track

    def describe(self):
        f = self.fit
        if f is None:
            return "没有可比对的真值"
        if self.state == "unknown":
            return "跟人声对不上(吻合度只有 %.0f%%),也可能是片源的声音被换成了配音" % (f.gain * 100)
        if self.state == "wrong":
            return "%s跟片源对不上(吻合度只有 %.0f%%)" % ("按人声核对," if self.track == "人声" else "", f.gain * 100)
        what = []
        if f.rate != 1.0:
            what.append("帧率比 %.4f" % f.rate)
        o = f.offsets
        what.append("偏移 %+.2f 秒" % o[0] if len(o) == 1 else
                    "分 %d 段偏移 %s 秒" % (len(o), "/".join("%+.2f" % x for x in o[:6]) + ("…" if len(o) > 6 else "")))
        return "%s吻合度 %.0f%%→%.0f%%,%s" % ("按人声核对," if self.track == "人声" else "", f.before * 100, f.gain * 100,
                                         "、".join(what))


def judge(times, tracks):
    """tracks:[(轨道序号, 出现时刻)],按可信程度排。逐条比,够好就停。"""
    best = None
    need = FULL * len(moments(times))
    for index, ref in tracks:
        if len(moments(ref)) < need:                 # 只标外语片段的轨,台词大多不在上面,不能当真值
            continue
        f = fit(times, ref)
        if f and (best is None or f.sure > best[1].sure):
            best = (index, f)
        if best and best[1].gain >= GOOD:
            break
    if best is None:
        return Verdict("unknown")
    index, f = best
    if not f.passes():
        return Verdict("wrong", f, index)
    return Verdict("ok" if f.worst_move(times) < FELT else "fix", f, index)
