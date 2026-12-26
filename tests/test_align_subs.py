# -*- coding: utf-8 -*-
"""align_subs 对着假 Plex 跑:四种判定各自该做什么、不该做什么。"""
import io, json, os, random, sys, tempfile
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="align_subs_test_")
LOG, SET, FILM = (os.path.join(TMP, n) for n in ("subs.log", "settings.json", "film.mkv"))
io.open(SET, "w").write(json.dumps({"Plex users": [["u", "tok"]]}))
io.open(FILM, "wb").write(b"x" * 100)
os.environ.update(SUBS_LOG=LOG, PD_SETTINGS=SET, SUBS_STATE=os.path.join(TMP, "state.json"), SUBS_COPIES=os.path.join(TMP, "copies"))
sys.path.insert(0, os.path.join(HERE, "..", "tools", "subs"))
import align_subs as G

G.time.sleep = lambda *_: None
fails = []


def check(name, ok, extra=""):
    print("  %-4s %s%s" % ("OK" if ok else "FAIL", name, ("  " + str(extra)) if extra else ""))
    if not ok:
        fails.append(name)


def talk(seed, n=700):
    r, t, out = random.Random(seed), 30.0, []
    for _ in range(n):
        t += 1.5 + 5 * r.random()
        out.append(t)
    return out


def srt(times):
    s = lambda v: "%02d:%02d:%02d,%03d" % (v // 3600, v // 60 % 60, v % 60, int(v * 1000) % 1000)
    return "".join("%d\n%s --> %s\n台词\n\n" % (i + 1, s(t), s(t + 1)) for i, t in enumerate(times))


FILM_TALK = talk(1)


class Plex(object):
    def __init__(self, subs, refuse=False, mangle=False):
        self.refuse, self.mangle, self.calls, self.nid = refuse, mangle, [], 500
        self.subs = [dict(id=100 + i, streamType=3, key="k", title=n, codec=c, language=la, text=t) for i, (n, c, la, t) in enumerate(subs)]

    def __call__(self, method, path, body=None, ctype=None, js=True, timeout=180):
        p, _, qs = path.partition("?")
        q = dict(urllib.parse.parse_qsl(qs))
        if method != "GET":
            self.calls.append((method, p, q))
        if p == "/library/metadata/1":
            return 200, {"Metadata": [{"title": "片子", "duration": 1, "Media": [{"id": 9, "Part": [
                {"id": 5, "file": FILM, "Stream": [dict(s) for s in self.subs]}]}]}]}
        if p.startswith("/library/streams/"):
            hit = [s for s in self.subs if str(s["id"]) == p.rsplit("/", 1)[1]]
            if method == "DELETE":
                self.subs = [s for s in self.subs if s not in hit]
                return 200, {}
            return (200, hit[0]["text"].encode("utf-8")) if hit else (404, b"")
        if method == "POST":
            if self.refuse:
                return 500, b""
            self.nid += 1
            t = body.decode("utf-8")
            name, _, lang = q["title"].rsplit(".", 1)[0].rpartition(".")      # 照真 Plex:倒数第二段是语言
            self.subs.append(dict(id=self.nid, streamType=3, key="k", title=q["title"].rsplit(".", 1)[0], codec=q["format"],
                                  language={"zh": "中文", "eng": "English"}.get(lang),
                                  text=srt([x + 5 for x in G.cue_starts(t)]) if self.mangle else t))
        return 200, {}


def run(plex, *extra, **kw):
    if os.path.exists(LOG):
        os.remove(LOG)
    if os.path.exists(os.environ["SUBS_STATE"]) and not kw.get("keep_state"):
        os.remove(os.environ["SUBS_STATE"])
    G.px, G._logged[0] = plex, 0
    G.filmref.tracks = lambda path, log=None: kw.get("tracks", [(3, FILM_TALK)])
    G.filmref.speech = lambda plex_file, path, log=None: kw.get("voice", [])
    sys.argv = ["align_subs.py", "--rk", "1"] + list(extra)
    G.main()
    return io.open(LOG, encoding="utf-8").read() if os.path.exists(LOG) else ""


print("一、本来就对:不动")
pl = Plex([("a", "srt", None, srt(FILM_TALK))])
lg = run(pl, "--apply")
check("ALIGNED,没有任何写操作", "ALIGNED" in lg and pl.calls == [], pl.calls)
check("再跑一次直接跳过", run(pl, "--apply", keep_state=True) == "")
check("--recheck 时重来", "ALIGNED" in run(pl, "--apply", "--recheck", keep_state=True))

print("二、差 20 秒:改写、换掉旧的、选中新的、复核、留备份")
early = srt([t - 20 for t in FILM_TALK])
pl = Plex([("Some.Film.2020.x264-GRP", "srt", None, early)])
lg = run(pl)
check("干跑只说不做", "PLAN" in lg and "+20.0" in lg and pl.calls == [], lg.strip()[-100:])
lg = run(pl, "--apply")
check("SHIFTED 且复核通过", "SHIFTED" in lg and "复核通过" in lg, lg.strip()[-120:])
check("只剩新的那条,时间已准", [s["id"] for s in pl.subs] == [501] and max(abs(a - b) for a, b in zip(G.cue_starts(pl.subs[0]["text"]), FILM_TALK)) < 0.05)
check("先传后删再选中,带版本号和扩展名", [c[0] for c in pl.calls] == ["POST", "DELETE", "PUT"] and pl.calls[0][2]["mediaItemID"] == "9" and
      pl.calls[0][2]["title"] == "Some.Film.2020.x264-GRP.zh.srt", pl.calls)
pl2 = Plex([("The.Rider.2017.chs.eng", "srt", "中文", early)])
lg = run(pl2, "--apply")
check("标题以 .eng 结尾的双语字幕(《骑士》):传回去仍是中文,再传一次后缀也不会越叠越长", [(s["title"], s["language"]) for s in pl2.subs] == [("The.Rider.2017.chs.eng.zh", "中文")] and
      G.upload_guard.title_for(pl2.subs[0]["title"], "srt") == "The.Rider.2017.chs.eng.zh.srt", pl2.subs[0]["title"])
day = os.path.join(TMP, "copies", os.listdir(os.path.join(TMP, "copies"))[0])
check("旧字幕原文在备份里", set(io.open(os.path.join(day, f), encoding="utf-8", newline="").read() for f in os.listdir(day)) == {early})

print("三、出岔子时")
pl = Plex([("a", "srt", None, early)], refuse=True)
lg = run(pl, "--apply")
check("传不上去:旧的还在,记 FAIL", "FAIL" in lg and [s["id"] for s in pl.subs] == [100], lg.strip()[-80:])
pl = Plex([("a", "srt", None, early)], mangle=True)
lg = run(pl, "--apply")
check("取回来一核对还是不准:记 FAIL,不许记 SHIFTED", "FAIL" in lg and "SHIFTED" not in lg, lg.strip()[-120:])
pl = Plex([("a", "srt", None, early), ("用户自己传的英文", "srt", "English", "x")])
lg = run(pl, "--apply")
check("会顶掉别的同格式字幕:不动", "SKIP" in lg and pl.calls == [], lg.strip()[-100:])

print("四、不是这部片的:原样留着,记下来")
pl = Plex([("Other.Episode", "srt", None, srt(talk(2)))])
lg = run(pl, "--apply")
check("WRONG,没有写操作,记录里是 wrong", "WRONG" in lg and pl.calls == [] and G.filmref.recall(100) == "wrong", lg.strip()[-120:])
pl = Plex([("a", "srt", None, srt(FILM_TALK))])
lg = run(pl, "--apply", tracks=[(3, talk(2))], voice=FILM_TALK)
check("错的其实是自带的轨:听过人声就不冤枉字幕", "ALIGNED" in lg and "按人声" in lg and pl.calls == [], lg.strip()[-100:])
lg = run(Plex([("a", "srt", None, early)]), "--apply", tracks=[(3, FILM_TALK[::12])], voice=FILM_TALK)
check("自带的轨只标外语片段:改按人声,照样改准", "SHIFTED" in lg and "按人声" in lg, lg.strip()[-120:])
lg = run(Plex([("a", "srt", None, srt(FILM_TALK))]), "--apply", tracks=[("人声", talk(2))])
check("只有人声且对不上:不敢说字幕错,记 NOREF", "NOREF" in lg and "配音" in lg and G.filmref.recall(100) == "unknown", lg.strip()[-100:])
print("五、没有真值")
lg = run(Plex([("a", "srt", None, early)]), "--apply", tracks=[])
check("NOREF,不动", "NOREF" in lg and G.filmref.recall(100) == "unknown", lg.strip()[-80:])

print("\n%s" % ("全部通过" if not fails else "失败 %d 项: %s" % (len(fails), "、".join(fails))))
sys.exit(1 if fails else 0)
