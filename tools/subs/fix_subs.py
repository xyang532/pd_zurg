# -*- coding: utf-8 -*-
"""
fix_subs —— 自动挑一条**时间轴对得上**的中文字幕挂到 Plex 上。

为什么需要它:Plex 的 OpenSubtitles 选择是按热度排的,不是按发布版本匹配。实测《挽救计划》
被选中的是 5361 次下载的**枪版(TELESYNC)**字幕,而片源是 4K 零售版 —— 枪版开头早 61 秒、
结尾早 374 秒,偏移量在片中变化了 5 分钟,所以手动按 ms 调根本调不好:开头对准了结尾差 5 分钟。

做法两步,第二步才是关键:
  ① 按发布名打分挑候选 —— 枪版/CAM 一律拒;分辨率、片源类型对得上的优先;热度只做同分tie-break。
  ② **挂上去之后把字幕拉回来跟片子本身核对**(filmref + subsync,真值是片源自带字幕轨或人声)。对不上就
     换下一个;对得上但时间不准的先留下,随后由 align_subs 改写到准。片名对不上的排在最后也给
     机会(译名常常不同),别的片子过不了核对。真值取不到时退回旧办法:
     片名必须对得上,末条时间取几个候选的共识。

默认干跑,--apply 才改。只在发生变更时写 /log/subs.log。
"""
import argparse, io, json, os, re, sys, time
import urllib.request, urllib.parse, urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import filmref, subsync, upload_guard  # noqa: E402

# 两个路径可用环境变量改指,只为单测不往真日志里写假行
LOG_PATH = os.environ.get("SUBS_LOG", filmref.BASE + "/log/subs.log")
SETTINGS = os.environ.get("PD_SETTINGS", filmref.BASE + "/config/settings.json")

MIN_CUES = 100           # 条目太少不像完整字幕
MAX_UNNAMED = 3          # 片名对不上的候选最多挂几个来核对

# 枪版类:片长、剪辑点、帧率都和零售版不同,时间轴必然对不上
BAD_SRC = re.compile(r"(?<![A-Za-z0-9])(TELESYNC|TS|CAM|HDCAM|HDTS|SCREENER|SCR|WORKPRINT|WP)(?![A-Za-z0-9])", re.I)
# 不同剪辑版:片长不同,除非片源本身也是该版本
CUTS = ("IMAX", "EXTENDED", "DIRECTORS", "UNCUT", "REMASTERED", "THEATRICAL")
TS_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")

ap = argparse.ArgumentParser()
ap.add_argument("--apply", action="store_true", help="真的改(默认干跑)")
ap.add_argument("--lang", default="zh", help="字幕语言代码")
ap.add_argument("--limit", type=int, default=5, help="单次最多处理几部")
ap.add_argument("--only", default="", help="只处理片名含该子串的")
# 事件触发时只处理刚入库的那一个条目 —— 中文片名经 ssh/locale 传不可靠,按 ratingKey 指
ap.add_argument("--rk", default="", help="只处理这些 ratingKey(逗号分隔)")
ap.add_argument("--mode", default="bad", choices=["bad", "missing", "recheck", "all"],
                help="bad=只修枪版类;missing=只补缺的;recheck=复查已挂的;all=全做")
ap.add_argument("--probe", type=int, default=4, help="每部片实测几个候选来取共识")
ap.add_argument("--sections", default="1,2", help="Plex 分区号,逗号分隔")
args = ap.parse_args()

CFG = json.load(io.open(SETTINGS, encoding="utf-8"))
BASE = os.environ.get("PLEX_URL", "http://127.0.0.1:32400")
TOK = os.environ.get("PLEX_TOKEN") or CFG["Plex users"][0][1]
_logged = [0]


def log(kind, msg):
    line = "%s %-8s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), kind, msg)
    with io.open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line)
    _logged[0] += 1
    print(line.rstrip())


def px(method, path, js=True, timeout=180, body=None):
    u = "%s%s%sX-Plex-Token=%s" % (BASE, path, "&" if "?" in path else "?", TOK)
    h = {"Accept": "application/json"} if js else {}
    if body is not None:
        h["Content-Type"] = "text/plain;charset=UTF-8"
    r = urllib.request.Request(u, data=body, headers=h)
    r.get_method = lambda: method
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            b = resp.read()
            if not js:
                return resp.status, b
            return resp.status, (json.loads(b)["MediaContainer"] if b.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception:
        return 0, {}


def is_zh(s):
    t = "%s%s%s" % (s.get("language") or "", s.get("languageTag") or "", s.get("languageCode") or "")
    if ("中文" in t) or ("zh" in t.lower()) or ("chi" in t.lower()):
        return True
    # **上传上去的字幕 Plex 不打语言标记**(lang=None)。只看 language 的话,自己传的、
    # align_subs 对齐后回传的、用户手工传的,统统会被当成"这片子没有中文字幕",于是每晚
    # 都去重挂一轮候选、挂完再删,把已经配好的条目搅成未选中状态(实测撞到《火焰杯》)。
    # 外挂且语言未知的一律当中文 —— fetch_subs / survey_subs / fix_select 用的是同一条规则。
    return bool(s.get("key")) and not t.strip()


def cues(text):
    out = []
    for h, m, s, ms in TS_RE.findall(text):
        out.append(int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0)
    return out


def fetch(stream_id):
    st, b = px("GET", "/library/streams/%s?download=1" % stream_id, js=False)
    return b.decode("utf-8", "replace") if st == 200 and b else ""


def against_film(text, path, duration):
    """跟片子核对。对得上返回 (条数, 首条, 末条, 吻合度, 说明),末条是校正之后的;对不上返回 None。"""
    c = cues(text)
    if len(c) < MIN_CUES * 2:
        return None
    j = filmref.judge(path, subsync.cue_starts(text), log)
    if j.state not in ("ok", "fix"):
        return None
    last = j.fit(max(c))
    if upload_guard.tail_too_far(duration, last):
        return None                      # 只有前半部的字幕也能条条对上
    return (len(c) // 2, min(c), last, j.fit.gain, j.describe())


def measure(stream_id, duration):
    """没有真值时:把挂上的字幕拉回来量时间码。返回 (条数, 首条, 末条) 或 None。"""
    c = cues(fetch(stream_id))
    if len(c) < MIN_CUES * 2:
        return None
    last = max(c)
    if last > duration + 5:
        return None                      # 末条超出片长 = 肯定不是这个片子/这个剪辑版
    return (len(c) // 2, min(c), last)


def consensus(measures, tol=60.0):
    """**判据是候选之间的一致性,不是某个绝对阈值。**

    绝对阈值(原来是"末条距片尾 ≤300 秒")会误杀:大片片尾字幕能长达 14 分钟,实测多个
    互相独立的哈利波特字幕都落在距片尾 840 秒 —— 几个不同来源一致指向同一位置,那个位置
    就是最后一句台词的真实位置。而枪版的问题恰恰是它**偏离**了这个共识(实测早 356 秒)。
    所以取末条时间的最大簇作为真值,簇外的判为不合格。
    """
    lasts = sorted(m[2] for m in measures)
    best, bestn = None, 0
    for x in lasts:
        n = sum(1 for y in lasts if abs(y - x) <= tol)
        if n > bestn:
            best, bestn = x, n
    return best, bestn


STOP = {"the", "a", "an", "of", "and", "in", "on", "to", "for", "part", "le", "la"}
MIN_TITLE_OVERLAP = 0.5


def toks(s):
    out = set()
    for w in re.split(r"[^0-9A-Za-z一-鿿]+", str(s or "")):
        w = w.lower().rstrip("s")
        if len(w) >= 2 and w not in STOP and not re.fullmatch(r"\d+", w):
            out.add(w)
    return out


NOISE = {"bluray", "blu", "ray", "webrip", "web", "dl", "hdrip", "brrip", "dvdrip", "remux",
         "x264", "x265", "h264", "h265", "hevc", "avc", "aac", "ac3", "dts", "hd", "ma",
         "1080p", "720p", "2160p", "480p", "1080i", "chs", "cht", "eng", "chi", "zh", "cn",
         "srt", "ass", "ssa", "sub", "简", "繁", "双语", "中英", "字幕", "国配", "特效"}


def same_film(sub_title, movie_titles):
    """**双向覆盖率取大**,门槛 0.7。

    单看"片名 token 被覆盖了多少"会被同系列电影骗过:《火焰杯》的 token 是
    {harry,potter,goblet,fire},而《密室》的候选贡献 {harry,potter} 正好 50% —— 压线通过,
    而区分度恰恰全在漏掉的那两个词上(实测踩到)。反过来只看候选覆盖率,又会被
    长片名的缩写发布骗过。取两者的大者,再剥掉发布噪声词,两类都挡得住。
    """
    st = toks(sub_title) - NOISE
    if not st:
        return False, 0.0
    for mt in movie_titles:
        mt2 = toks(mt) - NOISE
        if not mt2:
            continue
        inter = len(mt2 & st)
        if max(inter / float(len(mt2)), inter / float(len(st))) >= 0.7:
            return True, 1.0
    return False, 0.0


def score(title, res, file_name):
    """按发布名匹配度打分。热度只在同分时才起作用 —— 热度正是把枪版顶上来的元凶。"""
    t = title or ""
    if BAD_SRC.search(t):
        return None                     # 枪版一律拒,不给它进候选的机会
    sc = 0
    m = re.search(r"(2160|1080|720)(?=p)", t, re.I)
    if m:
        sc += 3 if int(m.group()) == res else -2
    if re.search(r"(?<![A-Za-z0-9])(BluRay|BDRemux|REMUX|WEB-?DL)(?![A-Za-z0-9])", t, re.I):
        sc += 2
    elif re.search(r"(?<![A-Za-z0-9])(WEBRip|HDRip|BRRip|DVDRip)(?![A-Za-z0-9])", t, re.I):
        sc += 1
    for cut in CUTS:
        in_sub = re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % cut, t, re.I)
        in_file = re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % cut, file_name or "", re.I)
        if bool(in_sub) != bool(in_file):
            sc -= 3                     # 剪辑版不一致 = 片长不同
    return sc


def items():
    for sec in args.sections.split(","):
        st, d = px("GET", "/library/sections/%s/all" % sec.strip())
        typ = None
        for it in (d.get("Metadata") or []):
            if it.get("type") == "show":
                typ = "4"
                break
        if typ:
            st, d = px("GET", "/library/sections/%s/all?type=4" % sec.strip())
        for it in (d.get("Metadata") or []):
            yield it["ratingKey"]


def sub_streams(rk):
    """片上现有的全部字幕流。每次现查 —— 挂过、删过之后,片上还剩什么只有 Plex 说了算。"""
    st, d = px("GET", "/library/metadata/%s" % rk)
    md = (d.get("Metadata") or [{}])[0]
    return [s for m in md.get("Media") or [] for p in m.get("Part") or []
            for s in p.get("Stream") or [] if s.get("streamType") == 3]


def find_ext(rk, title):
    """片上标题为 title 的外挂字幕的 stream id;没有返回 None。"""
    for s in sub_streams(rk):
        if s.get("key") and upload_guard.bare(s.get("title")) == upload_guard.bare(title):
            return s["id"]
    return None


def attach(rk, s):
    """把一条搜索结果挂上并等它生效,返回 stream id。"""
    q = urllib.parse.urlencode({"key": s["key"], "language": args.lang})
    st, _ = px("PUT", "/library/metadata/%s/subtitles?%s" % (rk, q))
    if st != 200:
        return None
    for _ in range(10):
        time.sleep(4)
        sid = find_ext(rk, str(s.get("title") or ""))
        if sid:
            return sid
    return None


def ensure(rk, title):
    """确保片上有标题为 title 的外挂字幕,返回它的 stream id;找不回返回 None。

    **Plex 挂搜索结果字幕会顶替同语言上一条,不是追加**(1.43.2 实测:挂 A → 挂 B → A 立刻消失)。
    逐个挂候选量完之后,片上只剩最后挂的那个 —— 赢家若不是它,删完落选就一条不剩,日志却照写
    FIXED(《完美的日子》实撞)。所以收尾按标题核对,**缺了才重挂**:已在片上时再挂,旧版 Plex
    是追加语义,实测造出过 16 条同名重复。搜索结果的 key 是临时的,重挂要重新搜一次拿新的。
    """
    sid = find_ext(rk, title)
    if sid:
        return sid
    st, sd = px("GET", "/library/metadata/%s/subtitles?language=%s" % (rk, args.lang))
    for c in sd.get("Stream") or []:
        if str(c.get("title") or "") == title:
            return attach(rk, c)
    return None


def upload(rk, stream, text):
    """把存下的原文重新传上去。"""
    fmt = str(stream.get("codec") or "srt")
    q = {"title": upload_guard.title_for(stream.get("title"), fmt), "format": fmt}
    px("POST", "/library/metadata/%s/subtitles?%s" % (rk, urllib.parse.urlencode(q)),
       js=False, body=text.encode("utf-8"))


def main():
    done = 0
    keep = set(x for x in args.rk.split(",") if x)
    for rk in items():
        if keep and str(rk) not in keep:
            continue
        if done >= args.limit:
            log("SKIP", "已达单次上限 %d,其余留待下次" % args.limit)
            break
        st, d = px("GET", "/library/metadata/%s" % rk)
        md = (d.get("Metadata") or [{}])[0]
        name = md.get("title") or ""
        if md.get("grandparentTitle"):
            name = "%s S%02dE%02d" % (md["grandparentTitle"],
                                      md.get("parentIndex") or 0, md.get("index") or 0)
        if args.only and args.only not in name:
            continue
        dur = (md.get("duration") or 0) / 1000.0
        if dur <= 0:
            continue
        subs, res, fname, path = [], 0, "", ""
        for m in md.get("Media") or []:
            res = int(re.sub(r"\D", "", str(m.get("videoResolution") or "0")) or 0) or res
            if str(m.get("videoResolution") or "").lower() == "4k":
                res = 2160
            for p in m.get("Part") or []:
                path = path or p.get("file") or ""
                fname = os.path.basename(p.get("file") or "") or fname
                subs += [s for s in (p.get("Stream") or []) if s.get("streamType") == 3]
        zsubs = [s for s in subs if is_zh(s)]
        embedded = [s for s in zsubs if not s.get("key")]
        external = [s for s in zsubs if s.get("key")]

        if embedded:
            continue                                   # 片源自带中文,不动
        # 核对过、确定不是这部片的不算"已有":当成没有中文去找,找到了就换掉它
        state = filmref.load_state()
        if external and args.mode == "missing" and all(filmref.recall(s["id"], state) == "wrong" for s in external):
            replacing, external = external, []
        else:
            replacing = []
        bad_now = any(BAD_SRC.search(str(s.get("title") or "")) for s in external)
        # recheck/all 模式下,已挂的也要重新验一遍(上一版代码会把落选候选留在片上)
        if external and not bad_now and args.mode not in ("recheck", "all"):
            continue
        if not external and args.mode in ("bad", "recheck"):
            continue
        if external and bad_now and args.mode == "missing":
            continue

        st, sd = px("GET", "/library/metadata/%s/subtitles?language=%s" % (rk, args.lang))
        cands = sd.get("Stream") or []
        names = [md.get("originalTitle"), md.get("title"), md.get("grandparentTitle"),
                 os.path.splitext(fname)[0]]
        tracks = filmref.tracks(path, log)
        scored, unnamed, wrong_film = [], [], 0
        for s in cands:
            same, ratio = same_film(s.get("title"), [n for n in names if n])
            wrong_film += not same
            if not same and not tracks:
                continue
            sc = score(s.get("title"), res, fname)
            if sc is None:
                continue
            (scored if same else unnamed).append((sc, int(s.get("score") or 0), s))
        for x in (scored, unnamed):
            x.sort(key=lambda x: (-x[0], -x[1]))
        scored = scored[:args.probe] + unnamed[:MAX_UNNAMED]
        first_unnamed = len(scored) - len(unnamed[:MAX_UNNAMED])
        why = ("当前是枪版类字幕" if bad_now
               else "现有的跟片子对不上" if replacing
               else ("复查已挂的" if external else "没有中文字幕"))
        head = "%s (%sp, %s)" % (name[:40], res, why)
        if not scored:
            log("NONE", "%s -> %d 个候选无一可用(片名对不上 %d 个,其余枪版类或无结果)"
                % (head, len(cands), wrong_film))
            continue
        if not args.apply:
            log("PLAN", "%s -> 首选 %s (匹配分 %d, 下载 %s)"
                % (head, str(scored[0][2].get("title"))[:52], scored[0][0], scored[0][1]))
            done += 1
            continue

        # 既有外挂要**在挂候选之前**量:挂候选会把它顶掉(见 ensure),顶掉之后就量不到了。
        # 找不到替代也要处理"可证伪为错"的既有字幕:末条超出片长 = 铁定不是这个剪辑版,
        # 留着它比没有更糟(用户会以为字幕坏了却不知道为什么)。
        kept, texts = [], {}
        for old_s in external + replacing:
            texts[old_s["id"]] = fetch(old_s["id"])
            if texts[old_s["id"]]:
                filmref.keep_copy(rk, old_s, texts[old_s["id"]])
        for old_s in replacing:
            kept.append(old_s)
        for old_s in external:
            if measure(old_s["id"], dur) is None:
                st0, b0 = px("GET", "/library/streams/%s?download=1" % old_s["id"], js=False)
                c0 = cues(b0.decode("utf-8", "replace")) if st0 == 200 else []
                if c0 and max(c0) > dur + 5:
                    px("DELETE", "/library/streams/%s" % old_s["id"])
                    log("DROP", "%s -> 摘掉既有字幕 %s(末条 %.0fs 超出片长 %.0fs)"
                        % (head, str(old_s.get("title"))[:40], max(c0), dur))
                    continue
            kept.append(old_s)

        # 先把前几个候选各挂一次量出时间码,再由"共识"决定谁对
        probed = []
        for i, (sc, dl, s) in enumerate(scored):
            if i >= first_unnamed and probed:
                break                    # 片名对得上的里已经有能用的,不必再试别的
            sid = attach(rk, s)
            if not sid:
                log("TRY", "%s 挂载没生效" % str(s.get("title"))[:50])
                continue
            m = against_film(fetch(sid), path, dur) if tracks else None
            if m is None and i < first_unnamed and (not tracks or filmref.voice_only(tracks)):
                m = measure(sid, dur)    # 没法跟片子核对:片名对得上的按旧办法量
            if m is None:
                log("TRY", "%s 落选:%s" % (str(s.get("title"))[:50],
                                         "跟片子对不上" if tracks else "条目过少或末条超出片长"))
                px("DELETE", "/library/streams/%s" % sid)
                continue
            probed.append((sc, dl, s, sid, m))

        winner = None
        if not probed:
            log("NOFIX", "%s -> %s" % (head, "试了 %d 个候选,没有一个跟片子对得上" % min(len(scored), args.probe + MAX_UNNAMED)
                                       if tracks else "候选都量不出有效时间码"))
        elif any(len(p[4]) == 5 for p in probed):        # 跟片子核对过、对得上的
            winner = max((p for p in probed if len(p[4]) == 5), key=lambda p: (p[4][3] >= subsync.GOOD, p[0], p[4][3], p[1]))
        else:
            truth, votes = consensus([p[4] for p in probed])
            agree = [p for p in probed if abs(p[4][2] - truth) <= 60.0]
            # 末条不得早于片长的 75%,**不论几票**(upload_guard 第 3 条):原来只管单候选,
            # 分 CD / 别集的字幕抱团时照样过 —— 越狱 S04E02 就这样挂上了 4/4 一致的 S04E05 字幕
            if upload_guard.tail_too_far(dur, truth):
                log("NOFIX", "%s -> %d/%d 个候选的末条都在片尾前 %.0fs(%.0f%%),像分段、别集或别的剪辑版,不挂"
                    % (head, votes, len(probed), dur - truth, 100.0 * (dur - truth) / dur))
            else:
                winner = max(agree, key=lambda p: (p[0], p[1])) if agree else None
                if winner is None:
                    log("NOFIX", "%s -> %d 个候选彼此不一致,无法确定哪个对" % (head, len(probed)))
        for p in probed:
            if winner is None or p[3] != winner[3]:
                px("DELETE", "/library/streams/%s" % p[3])   # 已被顶掉的会 404,无害

        if winner is None:
            # 没换成:探测时顶掉的既有字幕要找回来。全部重挂完再查 —— 后挂的可能又顶掉先挂的
            for old_s in kept:
                if not ensure(rk, str(old_s.get("title") or "")) and texts.get(old_s["id"]):
                    upload(rk, old_s, texts[old_s["id"]])        # 搜索结果里没有的(上传来的)用存下的原文传回去
            lost = [s for s in kept if not find_ext(rk, str(s.get("title") or ""))]
            if lost:
                log("LOST", "%s -> 探测候选时顶掉了既有字幕且找不回:%s(搜索结果里没有,"
                    "多半是上传来的,得重新上传)"
                    % (head, ", ".join(str(s.get("title"))[:40] for s in lost)))
            done += 1
            continue

        wt = str(winner[2].get("title") or "")
        for old_s in kept:
            if str(old_s.get("title") or "") != wt:
                px("DELETE", "/library/streams/%s" % old_s["id"])
                log("DROP", "移除原有的 %s" % str(old_s.get("title"))[:56])
        # 赢家可能已被后挂的候选顶掉:核对、缺了重挂,再拉回来量一次 —— 量出来跟探测时
        # 一致才记 FIXED。只凭"流程走完了"就记,会把片上一条不剩写成成功。
        n, first, last = winner[4][:3]
        sid = ensure(rk, wt)
        m = (len(cues(fetch(sid))) // 2,) if sid else None
        if m is None or m[0] != n:
            log("LOST", "%s -> 赢家 %s 被后挂的候选顶掉,%s"
                % (head, wt[:46], "重挂没成功(搜索结果里已没有它)" if not sid
                   else "重挂后量出 %s 条,跟探测时的 %d 条对不上" % (m[0] if m else "不出", n)))
        else:
            log("FIXED", "%s -> %s;%d 条,%s,末条距片尾 %.0fs"
                % (head, wt[:46], n, winner[4][4] if len(winner[4]) == 5 else
                   "没法跟片子核对,%d/%d 个候选一致" % (votes, len(probed)), dur - last))
        done += 1
    if not _logged[0]:
        print("(无需变更,未写 log)")


if __name__ == "__main__":
    main()
