# -*- coding: utf-8 -*-
"""字幕核对的核心:subsync(对不对得上、怎么校正)、mkvindex(从索引读时刻)、filmref(挑真值、听人声)。

起因是《冬天的故事》(2026-12-25):字幕按 24 帧做、片源 23.976 帧,旧工具抽三段量到偏差 19.9/22.6/25.1 秒,
每段都差一点没过门槛,就整体挪了个中间值,头尾各差 2–4 秒还当成功。下面的合成数据按真实形状造。
"""
import io, os, random, struct, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="subsync_test_")
os.environ["SUBS_STATE"], os.environ["SUBS_REF_CACHE"] = os.path.join(TMP, "state.json"), os.path.join(TMP, "cache")
os.environ["SUBS_COPIES"] = os.path.join(TMP, "copies")
sys.path.insert(0, os.path.join(HERE, "..", "tools", "subs"))
import filmref, mkvindex, subsync as Y

fails = []


def check(name, ok, extra=""):
    print("  %-4s %s%s" % ("OK" if ok else "FAIL", name, ("  " + str(extra)) if extra else ""))
    if not ok:
        fails.append(name)


def film(n, seed, start=40.0):
    """一部片的台词时刻:有密有疏,偶尔一大段没人说话。"""
    r, t, out = random.Random(seed), start, []
    for _ in range(n):
        t += r.choice((1.3, 1.9, 2.4, 3.1, 4.5, 7.0)) + r.random() + (40 * r.random() if r.random() < 0.02 else 0)
        out.append(t)
    return out


def subtitle(speech, seed, keep=0.8, jitter=0.08, undo=lambda t: t):
    """照着台词做的外挂字幕:有的句子并掉了,出字时刻有零点几秒的手误,时间轴是另一个版本的(undo)。"""
    r = random.Random(seed)
    return [undo(t + r.gauss(0, jitter)) for t in speech if r.random() < keep]


def worst(f, sub, truth):
    return max(abs(f(s) - truth(s)) for s in sub)


REF = film(1500, 1)
print("一、各种错法都要认出来,并校正到 0.2 秒以内")
R24 = 24 / Y.NTSC
sub = subtitle(REF, 2)
v = Y.judge(sub, [(3, REF)])
check("本来就对:判 ok", v.state == "ok", v.describe())
for name, undo, truth in (
        ("整体早 22.9 秒", lambda t: t - 22.9, lambda s: s + 22.9),
        ("24 帧对 23.976 帧(《冬天的故事》)", lambda t: (t - 18.2) / R24, lambda s: s * R24 + 18.2),
        ("25 帧对 23.976 帧(《骑士》,片尾差 245 秒)", lambda t: (t + 6.9) / (25 / Y.NTSC), lambda s: s * 25 / Y.NTSC - 6.9)):
    sub = subtitle(REF, 3, undo=undo)
    v = Y.judge(sub, [(3, REF)])
    check(name, v.state == "fix" and len(v.fit.offsets) == 1 and worst(v.fit, sub, truth) < 0.2, v.describe())
steps = lambda t: t - (0.6 if t < 1200 else 5.5 if t < 3000 else 13.6)
sub = subtitle(REF, 4, keep=0.55, undo=steps)
v = Y.judge(sub, [(3, REF)])
check("每个广告位跳一次(《越狱》S04E18):分三段", v.state == "fix" and [round(o, 1) for o in v.fit.offsets] == [0.6, 5.5, 13.6],
      v.describe())
tail = subtitle(REF, 14)
tail = [t for t in tail if t < REF[-1] - 60] + [t + 118 for t in tail if t >= REF[-1] - 60][-12:]
v = Y.judge(tail, [(3, REF)])
check("只有片尾十来条跟别处凑巧对上(《谍影重重2》):不为它们单开一段", len(v.fit.offsets) == 1, v.describe())
longer = [t for t in REF]
cut = [t for t in REF if not 1500 < t < 1800 and not 3600 < t < 3900]
sub = subtitle(cut, 5, undo=lambda t: t - (0 if t < 1650 else 300 if t < 3750 else 600))
v = Y.judge(sub, [(3, longer)])
check("加长版的片子配院线版字幕,累计差 600 秒(《火星救援》)", v.state == "fix" and
      [round(o) for o in v.fit.offsets] == [0, 300, 600], v.describe())

print("二、不是这部片的一律不认;认错的余量要大")
nulls = []
for i in range(16):
    f = Y.fit(subtitle(film(400 + 60 * i, 100 + i), i), film(1300 - 60 * i, 500 + i))
    nulls.append(f.sure)
check("16 对乱配,净证据全是负数", max(nulls) < 0, "最高 %.0f,合格线 %.0f" % (max(nulls), Y.SURE))
check("判 wrong", Y.judge(subtitle(film(1200, 77), 1), [(3, REF)]).state == "wrong")
check("参照轨只标外语片段(《怪奇物语》S04E04):不当真值", Y.judge(sub, [(3, REF[::30][:49])]).state == "unknown")
check("没有真值:unknown", Y.judge(sub, []).state == "unknown")
check("第一条参照轨是坏的,第二条是好的:用第二条", Y.judge(subtitle(REF, 6), [(3, film(1500, 9)), (4, REF)]).track == 4)

print("三、特效字幕一句拆成几十行、双语分两行:不重复计票(《火焰杯》)")
noisy = sorted(subtitle(REF, 7) + [600 + 0.04 * i for i in range(400)] + subtitle(REF, 7))
v = Y.judge(noisy, [(3, REF)])
check("仍判 ok 且只有一段", v.state == "ok" and len(v.fit.offsets) == 1, v.describe())

print("四、改写文件:只动时间")
SRT = u"1\r\n00:00:59,999 --> 00:01:01,500\r\n12:30:45 见\r\n\r\n2\r\n01:00:00,000 --> 01:00:02,000\r\n再见\r\n"
f = Y.Fit(R24, [float("-inf")], [18.2], 0)
new, dropped = Y.rewrite(SRT, f)
check("srt:格式、正文里像时间的字都不动", new == u"1\r\n00:01:18,259 --> 00:01:19,762\r\n12:30:45 见\r\n\r\n2\r\n01:00:21,800 "
      u"--> 01:00:23,802\r\n再见\r\n" and not dropped, repr(new))
ASS = u"[Events]\nFormat: Layer, Start, End\nDialogue: 0,0:00:59.99,0:01:02.00,D,,0,0,0,,{\\t(0,100)}8:00:00.00 到\n"
new, _ = Y.rewrite(ASS, Y.Fit(1.0, [float("-inf")], [0.006], 0))
check("ass:百分秒进位正确", "0,0:01:00.00,0:01:02.01,D" in new and "8:00:00.00 到" in new, repr(new[-60:]))
f = Y.Fit(1.0, [float("-inf"), 100.0], [0.0, -50.0], 0)        # 字幕是加长版:60–100 秒的镜头片里没有
cues = u"".join(u"%d\n00:%02d:%02d,000 --> 00:%02d:%02d,500\n第%d句\n\n" % (i, t // 60, t % 60, t // 60, t % 60, t)
                for i, t in enumerate((10, 40, 70, 90, 110, 120), 1))
new, dropped = Y.rewrite(cues, f)
check("片里没有的镜头,字幕去掉而不是叠在下一段上", dropped == 2 and u"第70句" not in new and u"第90句" not in new and
      u"第110句" in new and Y.cue_starts(new) == [10, 40, 60, 70] and u"\n3\n" not in new and new.startswith("1\n"), new.replace("\n", "|"))

print("五、从 MKV 索引读时刻")


def el(eid, body):
    n = len(body)
    return bytes.fromhex("%x" % eid) + (bytes([0x80 | n]) if n < 127 else b"\x08" + struct.pack(">I", n)[0:4]) + body


def num(v):
    return v.to_bytes(max(1, (v.bit_length() + 7) // 8), "big")


def mkv(tracks, cues, cut_index=False):
    """tracks: [(号, 类型, 编码, 语言, 名字)];cues: [(毫秒, 轨道号, 有没有时长)]"""
    tr = el(0x1654AE6B, b"".join(el(0xAE, el(0xD7, num(n)) + el(0x83, num(ty)) + el(0x86, c.encode()) +
                                    el(0x22B59C, la.encode()) + el(0x536E, nm.encode())) for n, ty, c, la, nm in tracks))
    info = el(0x1549A966, el(0x2AD7B1, num(1000000)))
    cu = el(0x1C53BB6B, b"".join(el(0xBB, el(0xB3, num(t)) + el(0xB7, el(0xF7, num(n)) + el(0xF1, num(5)) +
                                                                (el(0xB2, num(900)) if d else b""))) for t, n, d in cues))
    cluster = el(0x1F43B675, b"\xec\x82xx" * 200)
    seek = lambda pos: el(0x114D9B74, el(0x4DBB, el(0x53AB, bytes.fromhex("1c53bb6b")) + el(0x53AC, struct.pack(">Q", pos))))
    before = len(seek(0)) + len(info) + len(tr) + len(cluster)
    body = (b"" if cut_index else seek(before)) + info + tr + cluster + cu
    return b"\x1aE\xdf\xa3\x84abcd" + b"\x18\x53\x80\x67\x08" + struct.pack(">I", len(body)) + body


def written(data, name):
    p = os.path.join(TMP, name)
    io.open(p, "wb").write(data)
    return p


T = [(1, 1, "V_MPEG4", "und", ""), (2, 2, "A_AAC", "jpn", ""), (3, 17, "S_TEXT/UTF8", "eng", "SDH"), (7, 17, "S_HDMV/PGS", "chi", "")]
C = [(int(t * 1000), 3, True) for t in REF[:60]] + [(int(t * 1000) + d, 7, d == 0) for t in REF[:60] for d in (0, 900)]
got = mkvindex.subtitle_times(written(mkv(T, C), "a.mkv"))
check("轨道序号按文件里的顺序数(和 Plex 的 index 一致)", sorted(got) == [2, 3], sorted(got))
check("文本轨 60 条,时刻准", len(got[2]["times"]) == 60 and abs(got[2]["times"][5] - REF[5]) < 0.002)
check("图形轨只取出现、不取擦除", len(got[3]["times"]) == 60 and got[3]["exact"])
C2 = [(t, n, False) for t, n, d in C]
check("图形轨没写时长:两种都留,标不精确", mkvindex.subtitle_times(written(mkv(T, C2), "b.mkv"))[3]["exact"] is False)
check("没有索引:返回空,不报错", mkvindex.subtitle_times(written(mkv(T, C, True), "c.mkv")) == {})
check("不是 mkv:返回空", mkvindex.subtitle_times(written(b"RIFF" + b"x" * 300, "d.avi")) == {})
check("文件被截断:不报错", isinstance(mkvindex.subtitle_times(written(mkv(T, C)[:2000], "e.mkv")), dict))

print("六、挑真值与听人声")
tr = lambda n, lang, codec="S_TEXT/UTF8", exact=True: {"times": REF[:n], "lang": lang, "codec": codec, "exact": exact, "name": "", "forced": False}
check("英文文本轨优先,只标外语片段的排除", [i for i, _ in filmref.pick({2: tr(900, "fre"), 3: tr(80, "eng"), 4: tr(1000, "eng", "S_HDMV/PGS"),
                                                              5: tr(950, "eng")})] == [5, 4, 2])
r = random.Random(3)
talk, level, t = [], [], 0.0
for i in range(400):
    pause, say = 0.4 + 3 * r.random(), 0.6 + 2 * r.random()
    level += [(t + 0.05 * k, -52 + r.random() * 4) for k in range(int(pause / 0.05))]
    t += 0.05 * int(pause / 0.05)
    talk.append(t)
    level += [(t + 0.05 * k, -25 + r.random() * 8) for k in range(int(say / 0.05))]
    t += 0.05 * int(say / 0.05)
on = filmref.onsets(level)
check("开口时刻找得准", len(on) >= 380 and sum(any(abs(a - b) < 0.11 for b in on) for a in talk) >= 380, len(on))
check("音量输出解析(静音写成 -inf)", filmref.parse_loudness("frame:0 pts:0 pts_time:0\nlavfi.x.RMS_level=-inf\nframe:1 pts:400 "
                                                "pts_time:0.05\nlavfi.x.RMS_level=-20.5\n") == [(0.0, -90.0), (0.05, -20.5)])
v = Y.judge(subtitle(talk, 8, undo=lambda t: t - 7), [("人声", on)])
check("按人声也能校正,日志里写明", v.state == "fix" and abs(v.fit.offsets[0] - 7) < 0.2 and "按人声" in v.describe(), v.describe())

print("七、判定记录")
filmref.remember(11, "wrong", 0.04)
filmref.remember(12, "ok", 0.8)
check("记得住", filmref.recall(11) == "wrong" and filmref.recall(12) == "ok")
st = filmref.load_state()
st["13"] = {"result": "aligned", "d": 0.0}
check("旧工具留下的记录不算数", filmref.recall(13, st) is None)

print("\n%s" % ("全部通过" if not fails else "失败 %d 项: %s" % (len(fails), "、".join(fails))))
sys.exit(1 if fails else 0)
