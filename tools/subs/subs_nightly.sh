#!/bin/sh
# **手动跑的批量补齐工具,不由计划任务调用。**
# 日常的"新片入库自动配字幕"由 subs_hook.py 接 Plex 的 library.new 事件完成 ——
# 用户 2026-08-03 明确:老片不要动,只管新进来的,而定时任务天然是扫全库。
#
# 顺序与 subs_hook.handle() 相同,只是不限定条目:先核对现有的,再给缺的(和对不上的)找,
# 找来的再核对一遍,最后把有字幕却没选中的补选上。全部在宿主机上跑,以 root 运行。
# 日志统一写 /volume1/docker/pd_zurg/log/subs.log,每步各自失败各自记,不互相拖累。
set -u

TOOLS=/volume1/docker/pd_zurg/pd_zurg/tools/subs
LOG=/volume1/docker/pd_zurg/log/subs.log
PLEX_N=${PLEX_N:-10}      # 受 Plex 挂载候选的往返时间限制
ASSRT_N=${ASSRT_N:-10}    # 受 assrt 速率限制
ALIGN_N=${ALIGN_N:-60}    # 每条约 5 秒

step() {
  _f=$1; shift
  /usr/bin/python3 "$TOOLS/$_f" --apply "$@" </dev/null \
    || echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') WARN     $_f 非零退出" >> "$LOG"
}

step align_subs.py --limit "$ALIGN_N"
step fix_subs.py --mode missing --limit "$PLEX_N"
step fetch_subs.py --limit "$ASSRT_N"
step align_subs.py --limit "$ALIGN_N"
step fix_select.py
