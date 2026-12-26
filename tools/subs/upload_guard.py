# -*- coding: utf-8 -*-
"""往 Plex 上传/挂载字幕之前的规矩,fetch_subs、fix_subs(容器里)和 align_subs(宿主机)共用这一份。

1. **按版本上传**。同一集/同一部挂了两个文件(两个 Media),上传接口
   `POST /library/metadata/{rk}/subtitles` 不带 `mediaItemID` 时一律落到 `Media[0]`;
   带上 `mediaItemID=<Media.id>` 才落到指定版本(网页版的字幕搜索和挂载都带这个参数)。

2. **上传会静默顶掉同一版本里同格式的全部外挂字幕**(2026-11-02 实测):往某版本传 srt,
   该版本已有的 srt 外挂(不论是上传的 transient=0 还是从 OpenSubtitles 挂载的 transient=1)
   都会消失,服务端日志里没有删除记录;不同格式(srt 与 ass)可以并存;新传的自动成为选中。
   全库 125 份上传字幕,同版本同格式两份的情况是 0 例。所以上传前必须先看会顶掉谁 ——
   用户手工传的字幕不能被我们的自动流程顶掉。

3. **整片字幕的末条不得早于片长的 75%,不论几个候选一致**。分 CD 的字幕(CD1/CD2 各约半部)、
   别集的字幕、别的剪辑版字幕会彼此抱团成"假共识":实测越狱 S04E02(双集合并,5186s)挂上
   4/4 一致的 S04E05 字幕,末条 2598s;《爵士春秋》2/4 抱团在 CD2 的 3631s;《致命魔术》挂着 CD1
   (末条 1:02:29,片长 130 分),用户看到一半字幕没了。大片片尾字幕最长约 14 分钟,25% 的余量足够。

4. **标题要带 `.zh.<格式>`**。Plex 把标题当文件名:最后一段当扩展名切掉,倒数第二段当语言。标题是
   `….chs.eng` 的双语字幕因此被标成英文(12-25《骑士》实测),流程就以为这部片还没有中文、又去挂一份;
   没有语言段的标成"未知"。所以上传一律走 title_for()。
"""

import re

EXT = re.compile(r"\.(srt|ass|ssa|zh)$", re.I)


def bare(title):
    """去掉扩展名和语言后缀的名字。Plex 会把 `.zh` 留在显示名里,按标题找字幕时两边都要先过这一道。"""
    t = str(title or "")
    while EXT.search(t):
        t = EXT.sub("", t)
    return t


def title_for(title, fmt):
    """上传时用的标题:Plex 会标成中文。"""
    return "%s.zh.%s" % (bare(title) or "subtitle", fmt)


# 末条离片尾超过片长的这个比例 = 不是整片字幕。fetch_subs / fix_subs 只认这一份
MAX_TAIL_GAP = 0.25


def tail_too_far(duration, last):
    """末条离片尾超过片长的 MAX_TAIL_GAP(分段、别集或别的剪辑版的字幕)。片长未知时不判。"""
    return duration > 0 and (duration - last) > duration * MAX_TAIL_GAP


# Plex 的 codec 名:.ssa 传上去和 .ass 视作同一种(都是 ASS 家族),宁可多拦不漏拦
_FAMILY = {"ssa": "ass"}


def fmt_family(fmt):
    f = (fmt or "").lower().lstrip(".")
    return _FAMILY.get(f, f)


def clobbered(streams, fmt, keep=None):
    """往这个版本传 fmt 格式的字幕,会被 Plex 顺带顶掉的已有外挂字幕流。

    streams:该版本(Media 下所有 Part)的 Stream 列表;keep:本来就打算替换掉的那条(或几条)的 id
    (对轴改写后回传时,旧的那条被顶掉正是目的)。"""
    fam = fmt_family(fmt)
    keep = set(str(k) for k in (keep if isinstance(keep, (list, tuple, set)) else [keep]))
    return [s for s in streams
            if s.get("streamType") == 3 and s.get("key")
            and str(s.get("id")) not in keep and fmt_family(s.get("codec")) == fam]


def describe(streams):
    """日志里点名会被顶掉的是哪几条:id + 语言 + 来源(上传/挂载)。"""
    return "、".join("id=%s %s %s" % (s.get("id"), s.get("languageCode") or s.get("language") or "语言未知",
                                     "挂载" if str(s.get("transient")) == "1" else "上传")
                    for s in streams)
