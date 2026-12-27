"""任务取消：线程局部的取消事件。

渲染任务在后台线程执行；ffmpeg 子进程、Python 渲染循环都可以通过 `check()`
检查当前线程是否被要求取消。取消时抛 `Cancelled`，由任务调度器统一置为 cancelled。
"""
from __future__ import annotations

import threading

_local = threading.local()


class Cancelled(Exception):
    """当前任务被用户取消。"""


def set_event(event: threading.Event | None) -> None:
    _local.event = event


def get_event() -> threading.Event | None:
    return getattr(_local, "event", None)


from contextlib import contextmanager


def check() -> None:
    """若当前线程绑定的任务已被取消，抛 Cancelled。"""
    ev = get_event()
    if ev is not None and ev.is_set():
        raise Cancelled("任务已取消")


@contextmanager
def scoped_event(event: threading.Event | None):
    """临时绑定取消事件并在退出时恢复原事件，避免单镜头同线程执行时清空主任务取消状态。"""
    prev = get_event()
    set_event(event)
    try:
        yield
    finally:
        set_event(prev)
