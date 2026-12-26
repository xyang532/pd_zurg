# -*- coding: utf-8 -*-
"""align_subs —— 把外挂中文字幕跟**片子本身**核对一遍,时间不对的改写到对。

真值是片源自带字幕轨整部片的出现时刻,没有的话用人声(filmref);判断和校正都在 subsync。每条外挂中文字幕
得到四种判定之一,写进 subs.log 和 align_state.json:
  ALIGNED  本来就对
  SHIFTED  改写后对了(改完重新下载、重新核对过才算)
  WRONG    不是这部片或这个剪辑版的,原样留着;fix_subs / fetch_subs 会把它当成"没有中文"去找替代
  NOREF    没法核对:字幕太短,或音轨解不出来

对齐靠**改写字幕文件再传回去**,不用 Plex 的 offset:那个值由客户端自己应用,服务端看不到效果,
也表达不了帧率和分段。默认干跑,--apply 才改。
"""
import argparse, io, json, os, re, sys, time
import urllib.request, urllib.parse, urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import filmref, subsync, upload_guard  # noqa: E402

CFG_PATH = os.environ.get("PD_SETTINGS", filmref.BASE + "/config/settings.json")
LOG_PATH = os.environ.get("SUBS_LOG", filmref.BASE + "/log/subs.log")
PLEX_URL = os.environ.get("PLEX_URL", "http://127.0.0.1:32400")
host_path = filmref.host_path
cue_starts = subsync.cue_starts

_cfg = [None]
_logged = [0]


def cfg():
    if _cfg[0] is None:
        c = json.load(io.open(CFG_PATH, encoding="utf-8"))
        _cfg[0] = (PLEX_URL, os.environ.get("PLEX_TOKEN") or c["Plex users"][0][1])
    return _cfg[0]


def log(kind, msg):
    line = "%s %-8s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), kind, msg)
    with io.open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line)
    _logged[0] += 1
    print(line.rstrip())


def px(method, path, body=None, ctype=None, js=True, timeout=180):
    base, tok = cfg()
    u = "%s%s%sX-Plex-Token=%s" % (base, path, "&" if "?" in path else "?", tok)
    h = {"Accept": "application/json"} if js else {"Accept": "text/plain, */*; q=0.01"}
    if ctype:
        h["Content-Type"] = ctype
    r = urllib.request.Request(u, data=body, headers=h)
    r.get_method = lambda: method
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            b = resp.read()
            return resp.status, (json.loads(b)["MediaContainer"] if js and b.strip() else b)
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception:
        return 0, {}


def is_zh(s):
    t = "%s%s%s" % (s.get("language") or "", s.get("languageTag") or "", s.get("languageCode") or "")
    if ("中文" in t) or ("zh" in t.lower()) or ("chi" in t.lower()):
        return True
    # 我们自己上传的字幕 Plex 不打语言标记(lang=None),按 language 判会全漏掉
    return bool(s.get("key")) and not t.strip()


def download(sid):
    st, b = px("GET", "/library/streams/%s?download=1" % sid, js=False)
    return b.decode("utf-8", "replace") if st == 200 and b else None


def external(rk, pid):
    """这个版本现有的外挂字幕流。"""
    md = (px("GET", "/library/metadata/%s" % rk)[1].get("Metadata") or [{}])[0]
    return [s for m in md.get("Media") or [] for p in m.get("Part") or [] if str(p.get("id")) == str(pid)
            for s in p.get("Stream") or [] if s.get("streamType") == 3 and s.get("key")]


def replace(rk, media, part, target, text, new_text):
    """用改写后的字幕换掉 target。返回新流 id;失败返回 None,旧的原样还在。"""
    fmt = "ass" if "Dialogue:" in new_text else "srt"
    title = str(target.get("title") or "aligned")
    if not title.lower().endswith((".srt", ".ass", ".ssa")):
        title += "." + fmt               # Plex 把标题当文件名去扩展名,不补就少一段
    filmref.keep_copy(rk, target, text)
    before = set(str(s["id"]) for s in external(rk, part["id"]))
    q = {"title": title, "format": fmt}
    if media.get("id") is not None:
        q["mediaItemID"] = media["id"]   # 不带就落到第一个版本
    st, _ = px("POST", "/library/metadata/%s/subtitles?%s" % (rk, urllib.parse.urlencode(q)),
               body=new_text.encode("utf-8"), ctype="text/plain;charset=UTF-8", js=False)
    if st != 200:
        return None
    for _ in range(10):
        time.sleep(3)
        new = [s for s in external(rk, part["id"]) if str(s["id"]) not in before]   # 认新流靠 id,标题会被改
        if new:
            break
    else:
        return None
    px("DELETE", "/library/streams/%s" % target["id"])    # 先传新的再删旧的,中途出错也不会一条不剩
    px("PUT", "/library/parts/%s?subtitleStreamID=%s&allParts=1" % (part["id"], new[0]["id"]))
    return new[0]["id"]


def check(rk, who, media, part, target, apply_):
    """核对一条外挂字幕,该改就改。返回判定。"""
    sid, streams = target["id"], part.get("Stream") or []
    path = host_path(part.get("file") or "")
    if not os.path.exists(path):
        log("SKIP", "%s -> 文件不在:%s" % (who, path[:60]))
        return "nofile"
    if not filmref.readable(path):
        # 不记状态:以后换到能读的片源还要重新核对
        log("DEAD", "%s -> 片源读不出字节(云端已经没了,归 rd_autoheal 换源):%s" % (who, os.path.basename(path)[:60]))
        return "dead"
    text = download(sid)
    if text is None:
        log("SKIP", "%s -> 取不到外挂字幕内容" % who)
        return "nosub"
    times = subsync.cue_starts(text)
    v = filmref.judge(part.get("file"), times, log, confirm=True)
    if v.state == "unknown":
        why = "字幕只有 %d 条" % len(times) if len(times) < subsync.MIN_CUES else v.describe()
        log("NOREF", "%s -> 没法核对:%s" % (who, why))
    elif v.state == "ok":
        log("ALIGNED", "%s -> 本来就对;%s" % (who, v.describe()))
    elif v.state == "wrong":
        log("WRONG", "%s -> %s,原样留着,等找到能对上的再换:%s" % (who, v.describe(), str(target.get("title"))[:50]))
    if v.state != "fix":
        filmref.remember(sid, v.state, v.fit and v.fit.gain)
        return v.state

    new_text, dropped = subsync.rewrite(text, v.fit)
    what = v.describe() + ("、去掉片中没有的 %d 条" % dropped if dropped else "")
    if not apply_:
        log("PLAN", "%s -> 要改:%s" % (who, what))
        return "fix"
    fmt = "ass" if "Dialogue:" in new_text else "srt"
    hit = upload_guard.clobbered(streams, fmt, keep=sid)
    if hit:
        log("SKIP", "%s -> 要改:%s,但回传会顶掉这个版本的同格式外挂字幕(%s),不动"
            % (who, what, upload_guard.describe(hit)))
        return "clobber"
    new_id = replace(rk, media, part, target, text, new_text)
    if new_id is None:
        log("FAIL", "%s -> 改写后没传上去,旧的还在" % who)
        return "fail"
    # 可观测的证据:把 Plex 里那份重新取回来,再跟片子核对一遍
    back = download(new_id)
    again = filmref.judge(part.get("file"), subsync.cue_starts(back or ""), log)
    good = again.fit is not None and again.fit.before >= v.fit.gain - 0.05       # 不再校正,直接就有预期的吻合度
    log("SHIFTED" if good else "FAIL", "%s -> %s;改后复核%s" % (who, what, "通过" if good else "没过:" + again.describe()))
    filmref.remember(new_id, "ok" if good else again.state, again.fit and again.fit.before)
    return "shifted" if good else "fail"


def leaves(sections):
    for sec in sections.split(","):
        d = px("GET", "/library/sections/%s/all" % sec.strip())[1]
        if any(it.get("type") == "show" for it in (d.get("Metadata") or [])):
            d = px("GET", "/library/sections/%s/all?type=4" % sec.strip())[1]
        for it in d.get("Metadata") or []:
            yield str(it["ratingKey"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真的改(默认干跑)")
    ap.add_argument("--limit", type=int, default=5, help="单次最多核对几个版本")
    ap.add_argument("--only", default="", help="只处理片名含该子串的")
    # 中文片名经 ssh 传进来会被 locale 吃掉,按 ratingKey 指定才可靠
    ap.add_argument("--rk", default="", help="只处理这些 ratingKey(逗号分隔)")
    ap.add_argument("--sections", default="1,2")
    ap.add_argument("--recheck", action="store_true", help="连核对过的也重来")
    args = ap.parse_args()
    keep = [x.strip() for x in args.rk.split(",") if x.strip()]
    done = 0
    for rk in keep or leaves(args.sections):
        md = (px("GET", "/library/metadata/%s" % rk)[1].get("Metadata") or [{}])[0]
        name = md.get("title") or ""
        if md.get("grandparentTitle"):
            name = "%s S%02dE%02d" % (md["grandparentTitle"], md.get("parentIndex") or 0, md.get("index") or 0)
        if args.only and args.only not in name:
            continue
        media = md.get("Media") or []
        for i, m in enumerate(media):
            who = name[:30] + (" 第%d版" % (i + 1) if len(media) > 1 else "")
            for p in m.get("Part") or []:
                for s in p.get("Stream") or []:
                    if done >= args.limit:
                        break
                    if s.get("streamType") != 3 or not s.get("key") or not is_zh(s):
                        continue
                    if not args.recheck and filmref.recall(s["id"]):
                        continue
                    check(rk, who, m, p, s, args.apply)
                    done += 1
    if not _logged[0]:
        print("(没有需要处理的条目)")


if __name__ == "__main__":
    main()
