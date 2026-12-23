"""取流网关(Go 程序 streamgw,源码在本目录)。

设了 STREAM_GATEWAY_PORT 就启用:rclone 改连网关,网关把目录请求转给 zurg,文件内容自己从
Real-Debrid 取。去掉这个环境变量并重建容器,就回到 rclone 直连 zurg。
"""
import os
import threading
import time

BINARY = '/usr/local/bin/streamgw'
RESTART_DELAY = 3      # 起来不到 1 分钟又退出:多半是配置有问题,慢点重试
QUICK_RESTART = 0.2    # 跑得好好的突然退出:马上拉起,正在播的片少受影响


def start(zurg_port, logger, handler_factory):
    """启动网关并在它退出后拉起。返回 rclone 该连的端口;没启用时返回 None(照旧连 zurg)。"""
    port = os.getenv('STREAM_GATEWAY_PORT')
    if not port:
        return None
    if not os.path.exists(BINARY):
        logger.error(f"设了 STREAM_GATEWAY_PORT={port},但镜像里没有 {BINARY};rclone 仍直连 zurg")
        return None
    if os.getenv('ZURG_USER'):
        logger.error("取流网关不校验用户名密码,与 ZURG_USER 不能同时用;rclone 仍直连 zurg")
        return None
    os.environ['STREAMGW_LISTEN'] = f'0.0.0.0:{port}'
    os.environ['STREAMGW_ZURG'] = f'http://127.0.0.1:{zurg_port}'
    threading.Thread(target=_supervise, args=(logger, handler_factory), daemon=True).start()
    logger.info(f"取流网关端口 {port},目录来自 zurg 端口 {zurg_port}")
    return port


def _supervise(logger, handler_factory):
    while True:
        started = time.monotonic()
        process = handler_factory(logger).start_process('streamgw', '/', [BINARY])
        code = process.wait() if process else '启动失败'
        delay = QUICK_RESTART if time.monotonic() - started > 60 else RESTART_DELAY
        logger.error(f"streamgw 退出({code}),{delay} 秒后重启")
        time.sleep(delay)
