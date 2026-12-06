"""窗口贴边吸附与工作区还原。

修复点（与反馈一一对应）：

1. snp_logical_threshold —— 阈值按逻辑像素判定。
   旧实现在 100% 缩放下按物理像素比较，高 DPI 屏（scale > 1）上需要拖很远
   才吸附。这里把物理像素阈值除以缩放系数，得到逻辑像素阈值。

2. snp_workarea_edge —— 吸附按工作区（work area）边界。
   任务栏可能位于屏幕任意一边（含顶部），吸附目标必须基于扣除任务栏后的
   workarea，而不是整屏 bounds，否则窗口会被任务栏压住一半。

3. snp_drop_after_switch —— 落点按切换完成。
   跨工作区拖动时，工作区切换动画结束前落下的窗口只能挂起（pending），
   动画结束事件到达后才允许在目标工作区真正落点，避免窗口落在两个工作区
   的交界处。

4. snp_size_snapshot —— 还原按尺寸快照。
   进入吸附时保存吸附前的几何快照；还原一律使用该快照，而不是吸附前尺寸
   或当前窗口状态。用户中途最大化再最小化不会污染还原结果。

5. snp_split_ratio —— 分栏按独立比例。
   应用内分栏只保存归一化比例（0~1），像素宽度由当前窗口宽度 × 比例实时
   计算。窗口贴边/还原导致的尺寸重算不会清掉分栏。

6. snp_window_identity —— 状态按窗口标识。
   吸附/分栏/快照状态一律以稳定窗口标识（window_id）为键，而不是句柄、
   索引等易失标识；窗口重建后状态仍可找回。

模块只依赖标准库，所有几何量均为逻辑像素，数据结构统一使用可 JSON 序列化
的 dict，便于 load / replay / determinism 等流水线复用。
"""

from __future__ import annotations

import json
import math
import os

# ---------------------------------------------------------------------------
# 常量与小工具
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1

# 默认贴边阈值：物理像素（scale = 1.0 时与逻辑像素等价）。
DEFAULT_THRESHOLD_PX = 16

DEFAULT_SCREEN = {"x": 0, "y": 0, "width": 1920, "height": 1080}

EDGES = ("left", "right", "top", "bottom", "topleft", "topright",
         "bottomleft", "bottomright")


def _num(value, default=0.0):
    """尽量把 value 转成 float，失败时返回 default。"""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return float(default)
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return float(default)
    return float(default)


def _pick(payload, *keys, default=None):
    """从 dict 中按候选键名取值，兼容不同调用方的命名习惯。"""
    if isinstance(payload, dict):
        for key in keys:
            if key in payload and payload[key] is not None:
                return payload[key]
    return default


def _as_rect(value, default=None):
    """把 dict / 四元组 / 裸数值统一成 {x,y,width,height}。"""
    if default is None:
        default = {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}
    if isinstance(value, (int, float)):
        return {"x": 0.0, "y": 0.0,
                "width": _num(value), "height": _num(value)}
    if isinstance(value, (list, tuple)) and len(value) == 4:
        return {"x": _num(value[0]), "y": _num(value[1]),
                "width": _num(value[2]), "height": _num(value[3])}
    if isinstance(value, dict):
        return {
            "x": _num(value.get("x"), default.get("x", 0.0)),
            "y": _num(value.get("y"), default.get("y", 0.0)),
            "width": _num(value.get("width", value.get("w")),
                          default.get("width", 0.0)),
            "height": _num(value.get("height", value.get("h")),
                           default.get("height", 0.0)),
        }
    return dict(default)


def rect_right(rect):
    return _num(rect.get("x")) + _num(rect.get("width"))


def rect_bottom(rect):
    return _num(rect.get("y")) + _num(rect.get("height"))


def rect_contains(outer, inner):
    """inner 是否完全落在 outer 内（允许贴边）。"""
    return (_num(inner.get("x")) >= _num(outer.get("x")) - 1e-9
            and _num(inner.get("y")) >= _num(outer.get("y")) - 1e-9
            and rect_right(inner) <= rect_right(outer) + 1e-9
            and rect_bottom(inner) <= rect_bottom(outer) + 1e-9)


def _scale_of(payload):
    scale = _pick(payload, "scale", "scale_factor", "dpi_scale",
                  "device_pixel_ratio", default=1.0)
    scale = _num(scale, 1.0)
    return scale if scale > 0 else 1.0


# ---------------------------------------------------------------------------
# 屏幕 / 工作区 / 窗口 / 布局的规范化
# ---------------------------------------------------------------------------

def _screen_id(raw, index):
    value = _pick(raw, "id", "screen_id", "name", default=None)
    return str(value) if value is not None else f"screen-{index}"


def normalize_screen(raw, index=0):
    """规范单个屏幕：bounds、workarea（扣除任务栏）、scale。"""
    if not isinstance(raw, dict):
        raw = {}
    bounds = _as_rect(_pick(raw, "bounds", "screen", "rect",
                            default=DEFAULT_SCREEN),
                      default=DEFAULT_SCREEN)
    scale = _scale_of(raw)
    workarea = _pick(raw, "workarea", "work_area", "work_rect",
                     "available_rect", default=None)
    if workarea is not None:
        workarea = _as_rect(workarea, default=bounds)
    else:
        dock = _pick(raw, "dock", "taskbar", "panel", default=None)
        dock_edge = "bottom"
        dock_size = 0.0
        if isinstance(dock, dict):
            dock_edge = str(dock.get("edge", dock.get("position", "bottom")))
            dock_size = _num(dock.get("size", dock.get("thickness", 0)))
        elif isinstance(dock, (int, float)):
            dock_size = _num(dock)
        workarea = dict(bounds)
        if dock_size > 0:
            if dock_edge == "top":
                workarea["y"] = bounds["y"] + dock_size
                workarea["height"] = bounds["height"] - dock_size
            elif dock_edge == "bottom":
                workarea["height"] = bounds["height"] - dock_size
            elif dock_edge == "left":
                workarea["x"] = bounds["x"] + dock_size
                workarea["width"] = bounds["width"] - dock_size
            elif dock_edge == "right":
                workarea["width"] = bounds["width"] - dock_size
    return {
        "id": _screen_id(raw, index),
        "bounds": bounds,
        "workarea": workarea,
        "scale": scale,
        "workspace_id": str(_pick(raw, "workspace_id", "workspace",
                                  default="workspace-0")),
    }


def get_screen(layout, screen_id=None):
    screens = layout.get("screens") or []
    if not screens:
        return normalize_screen({}, 0)
    if screen_id is not None:
        for screen in screens:
            if screen["id"] == str(screen_id):
                return screen
    return screens[0]


def _window_id_of(raw):
    value = _pick(raw, "window_id", "id", "win_id", "stable_id",
                  "persistent_id", default=None)
    if value is not None:
        return str(value)
    pid = _pick(raw, "pid", "process_id", default=None)
    title = _pick(raw, "title", default=None)
    if pid is not None and title is not None:
        return f"win:{pid}:{title}"
    return "win:anonymous"


def normalize_window(raw, index=0):
    """规范单个窗口描述。"""
    if not isinstance(raw, dict):
        raw = {}
    geometry = _as_rect(_pick(raw, "geometry", "rect", "bounds", "frame",
                              default={"x": 100, "y": 100,
                                       "width": 800, "height": 600}),
                        default={"x": 100.0, "y": 100.0,
                                 "width": 800.0, "height": 600.0})
    state = str(_pick(raw, "state", "window_state", default="normal"))
    ratio = _pick(raw, "split_ratio", "ratio", "pane_ratio", default=None)
    if ratio is None:
        ratio_value = None
    else:
        ratio_value = _num(ratio, 0.5)
        if ratio_value > 1.0:  # 兼容百分数写法，如 30 表示 30%
            ratio_value /= 100.0
        ratio_value = min(1.0, max(0.0, ratio_value))
    return {
        "window_id": _window_id_of(raw),
        "screen_id": str(_pick(raw, "screen_id", "screen",
                               default="screen-0")),
        "workspace_id": str(_pick(raw, "workspace_id", "workspace",
                                  default="workspace-0")),
        "geometry": geometry,
        "state": state,
        "snap_edge": _pick(raw, "snap_edge", "edge", default=None),
        "restore_snapshot": _pick(raw, "restore_snapshot",
                                  "size_snapshot", "snapshot",
                                  default=None),
        "split_ratio": ratio_value,
    }


def normalize_layout(raw):
    """把任意输入规范成统一布局结构；裸标量退化为空布局。"""
    if not isinstance(raw, dict):
        raw = {}
    screens_raw = raw.get("screens")
    if not isinstance(screens_raw, list) or not screens_raw:
        screens_raw = [{}]
    windows_raw = raw.get("windows")
    if not isinstance(windows_raw, list):
        windows_raw = []
    return {
        "version": SCHEMA_VERSION,
        "screens": [normalize_screen(item, i)
                    for i, item in enumerate(screens_raw)],
        "windows": [normalize_window(item, i)
                    for i, item in enumerate(windows_raw)],
    }


def find_window(layout, window_id):
    for window in layout.get("windows", []):
        if window["window_id"] == str(window_id):
            return window
    return None


# ---------------------------------------------------------------------------
# 修复点 1：阈值按逻辑像素
# ---------------------------------------------------------------------------

def snp_logical_threshold(payload=None, **kwargs):
    """返回逻辑像素下的贴边阈值。

    输入可传 dict（含 scale / threshold_px 等键）或裸缩放系数。
    物理像素阈值 ÷ 缩放系数 = 逻辑像素阈值；scale=1 时二者相等。
    """
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif payload is None:
        data = dict(kwargs)
    else:
        # 裸数值视为缩放系数，例如 snp_logical_threshold(2)
        data = dict(kwargs)
        data.setdefault("scale", payload)

    scale = _scale_of(data)
    physical = _num(_pick(data, "threshold_px", "physical_threshold",
                          "threshold", default=DEFAULT_THRESHOLD_PX),
                    DEFAULT_THRESHOLD_PX)
    logical = physical / scale
    return {
        "scale": scale,
        "threshold_physical_px": physical,
        "threshold_logical_px": logical,
        # 判定时统一使用逻辑像素阈值
        "threshold": logical,
        "unit": "logical_px",
    }


# ---------------------------------------------------------------------------
# 修复点 2：吸附按工作区边界
# ---------------------------------------------------------------------------

def _detect_edge(workarea, drag, threshold):
    """根据拖动指针位置（逻辑像素）判断贴哪条边。"""
    if not isinstance(drag, dict):
        return None
    point = drag.get("pointer", drag.get("point", drag))
    px = _num(_pick(point, "x", default=drag.get("x")))
    py = _num(_pick(point, "y", default=drag.get("y")))
    near_left = abs(px - workarea["x"]) <= threshold
    near_right = abs(px - rect_right(workarea)) <= threshold
    near_top = abs(py - workarea["y"]) <= threshold
    near_bottom = abs(py - rect_bottom(workarea)) <= threshold
    if near_top and near_left:
        return "topleft"
    if near_top and near_right:
        return "topright"
    if near_bottom and near_left:
        return "bottomleft"
    if near_bottom and near_right:
        return "bottomright"
    if near_left:
        return "left"
    if near_right:
        return "right"
    if near_top:
        return "top"
    if near_bottom:
        return "bottom"
    return None


def _snap_rect(workarea, edge):
    """按 workarea 计算吸附目标矩形（任务栏在哪一边都不会被压住）。"""
    wa = dict(workarea)
    half_w = wa["width"] / 2.0
    half_h = wa["height"] / 2.0
    if edge == "left":
        return {"x": wa["x"], "y": wa["y"],
                "width": half_w, "height": wa["height"]}
    if edge == "right":
        return {"x": wa["x"] + half_w, "y": wa["y"],
                "width": half_w, "height": wa["height"]}
    if edge == "top":
        return {"x": wa["x"], "y": wa["y"],
                "width": wa["width"], "height": half_h}
    if edge == "bottom":
        return {"x": wa["x"], "y": wa["y"] + half_h,
                "width": wa["width"], "height": half_h}
    if edge == "topleft":
        return {"x": wa["x"], "y": wa["y"],
                "width": half_w, "height": half_h}
    if edge == "topright":
        return {"x": wa["x"] + half_w, "y": wa["y"],
                "width": half_w, "height": half_h}
    if edge == "bottomleft":
        return {"x": wa["x"], "y": wa["y"] + half_h,
                "width": half_w, "height": half_h}
    if edge == "bottomright":
        return {"x": wa["x"] + half_w, "y": wa["y"] + half_h,
                "width": half_w, "height": half_h}
    return None


def snp_workarea_edge(payload=None, **kwargs):
    """计算贴边吸附目标，边界一律取 workarea 而非整屏。"""
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif payload is None:
        data = dict(kwargs)
    else:
        data = dict(kwargs)

    screen = normalize_screen(data, 0)
    workarea = screen["workarea"]
    scale = screen["scale"]

    threshold_info = snp_logical_threshold(data)
    threshold = _num(_pick(data, "threshold_logical_px",
                           default=threshold_info["threshold_logical_px"]),
                     threshold_info["threshold_logical_px"])

    edge = _pick(data, "edge", "snap_edge", default=None)
    if edge is None:
        edge = _detect_edge(workarea,
                            data.get("drag", data.get("pointer", data)),
                            threshold)
    if edge is None or edge not in EDGES:
        return {
            "snapped": False,
            "edge": None,
            "rect": None,
            "workarea": workarea,
            "scale": scale,
            "threshold_logical_px": threshold,
        }

    target = _snap_rect(workarea, edge)
    return {
        "snapped": True,
        "edge": edge,
        "rect": target,
        "workarea": workarea,
        "bounds": screen["bounds"],
        "scale": scale,
        "threshold_logical_px": threshold,
    }


# ---------------------------------------------------------------------------
# 修复点 3：落点按切换完成
# ---------------------------------------------------------------------------

def _pending_geometry(data):
    geometry = _pick(data, "geometry", "rect", "bounds", default=None)
    if geometry is not None:
        return _as_rect(geometry)
    return None


def snp_drop_after_switch(payload=None, **kwargs):
    """跨工作区拖动的落点仲裁。

    工作区切换动画进行中（switching=True / phase != "completed"）时，
    drop 事件只能挂起；收到动画完成事件后才允许在目标工作区落点。
    """
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif payload is None:
        data = dict(kwargs)
    else:
        data = dict(kwargs)

    event = str(_pick(data, "event", "phase", "type", default="drag_move"))
    current_ws = str(_pick(data, "current_workspace_id", "workspace_id",
                           "workspace", default="workspace-0"))
    target_ws = str(_pick(data, "target_workspace_id", "to_workspace",
                          "target", default=current_ws))
    switching = bool(_pick(data, "switching", "animating",
                           "in_transition", default=False))
    phase = str(_pick(data, "phase", default="")).lower()
    if phase in ("running", "animating", "started", "begin"):
        switching = True

    pending = _pending_geometry(data)
    pending_drop = bool(_pick(data, "pending_drop", default=False))

    # 动画完成事件：挂起的落点可以在目标工作区落下
    if event in ("switch_completed", "switch_complete",
                 "workspace_settled", "animation_end", "animation_done") \
            or phase == "completed":
        return {
            "action": "drop",
            "dropped": True,
            "pending": False,
            "workspace_id": target_ws,
            "geometry": pending,
            "reason": "workspace_switch_completed",
        }

    if event in ("switch_start", "switch_started", "workspace_switch"):
        return {
            "action": "defer",
            "dropped": False,
            "pending": True,
            "workspace_id": target_ws,
            "geometry": pending,
            "reason": "workspace_switch_animating",
        }

    if event == "drop":
        if switching or (target_ws != current_ws):
            return {
                "action": "defer",
                "dropped": False,
                "pending": True,
                "workspace_id": target_ws,
                "geometry": pending,
                "reason": "workspace_switch_animating",
            }
        return {
            "action": "drop",
            "dropped": True,
            "pending": False,
            "workspace_id": current_ws,
            "geometry": pending,
            "reason": "workspace_ready",
        }

    # 拖动过程中的中间事件
    if switching or target_ws != current_ws or pending_drop:
        return {
            "action": "defer",
            "dropped": False,
            "pending": True,
            "workspace_id": target_ws,
            "geometry": pending,
            "reason": "workspace_switch_animating",
        }
    return {
        "action": "track",
        "dropped": False,
        "pending": False,
        "workspace_id": current_ws,
        "geometry": pending,
        "reason": "dragging",
    }


# ---------------------------------------------------------------------------
# 修复点 4：还原按尺寸快照
# ---------------------------------------------------------------------------

def snp_size_snapshot(payload=None, **kwargs):
    """吸附前保存几何快照 / 按快照还原。

    action="snapshot"（默认进入吸附时调用）：保存当前几何，返回快照表；
    action="restore"：忽略窗口当前状态（最大化/最小化等），严格按快照恢复。
    状态以 window_id 为键（见修复点 6）。
    """
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif payload is None:
        data = dict(kwargs)
    else:
        data = {"window_id": payload}
        data.update(kwargs)

    action = str(_pick(data, "action", "op", default="snapshot"))
    window_id = str(_pick(data, "window_id", "id", "win_id",
                          default="win:anonymous"))
    store = _pick(data, "store", "state", "snapshots", default=None)
    if not isinstance(store, dict):
        store = {}
    else:
        store = dict(store)

    if action in ("restore", "restore_snapshot"):
        snapshot = store.get(window_id)
        if snapshot is None:
            return {
                "action": "restore",
                "restored": False,
                "window_id": window_id,
                "geometry": None,
                "reason": "snapshot_missing",
                "store": store,
            }
        geometry = _as_rect(_pick(snapshot, "geometry", "rect",
                                  default=snapshot))
        return {
            "action": "restore",
            "restored": True,
            "window_id": window_id,
            "geometry": geometry,
            "state": "normal",
            "reason": "size_snapshot",
            "store": store,
        }

    # 默认：进入吸附，记录吸附前几何快照
    geometry = _as_rect(_pick(data, "geometry", "rect", "bounds",
                              default={"x": 0, "y": 0,
                                       "width": 0, "height": 0}))
    snapshot = {
        "window_id": window_id,
        "geometry": dict(geometry),
        "state": str(_pick(data, "state", default="normal")),
    }
    store[window_id] = snapshot
    return {
        "action": "snapshot",
        "saved": True,
        "window_id": window_id,
        "snapshot": snapshot,
        "geometry": dict(geometry),
        "store": store,
    }


# ---------------------------------------------------------------------------
# 修复点 5：分栏按独立比例
# ---------------------------------------------------------------------------

def _split_panes(geometry, ratio):
    """按当前窗口宽度 × 独立比例实时计算左右分栏像素宽度。"""
    left_width = round(geometry["width"] * ratio, 6)
    left = {
        "x": geometry["x"],
        "y": geometry["y"],
        "width": left_width,
        "height": geometry["height"],
    }
    right = {
        "x": geometry["x"] + left_width,
        "y": geometry["y"],
        "width": geometry["width"] - left_width,
        "height": geometry["height"],
    }
    return left, right


def snp_split_ratio(payload=None, **kwargs):
    """应用内分栏：只存归一化比例，像素宽度随窗口尺寸重算。

    - action="apply"（默认）：按比例与当前几何计算两个分栏；
    - action="resize"：窗口尺寸变化后沿用原比例重算，分栏不被清掉；
    - action="set_ratio"：用户拖动分隔条时更新比例。
    """
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif payload is None:
        data = dict(kwargs)
    else:
        data = {"window_id": payload}
        data.update(kwargs)

    action = str(_pick(data, "action", "op", default="apply"))
    window_id = str(_pick(data, "window_id", "id", "win_id",
                          default="win:anonymous"))
    store = _pick(data, "store", "state", "split_store", default=None)
    if not isinstance(store, dict):
        store = {}
    else:
        store = dict(store)

    ratio = _pick(data, "split_ratio", "ratio", "pane_ratio", default=0.5)
    ratio = _num(ratio, 0.5)
    if ratio > 1.0:
        ratio /= 100.0
    ratio = min(1.0, max(0.0, ratio))

    if action == "set_ratio":
        store[window_id] = ratio
        geometry = _as_rect(_pick(data, "geometry", "rect",
                                  default={"width": 0, "height": 0}))
        left, right = _split_panes(geometry, ratio)
        return {
            "action": "set_ratio",
            "window_id": window_id,
            "split_ratio": ratio,
            "geometry": geometry,
            "panes": {"left": left, "right": right},
            "store": store,
        }

    # apply / resize：比例优先取状态表中的独立比例，保证 resize 不被清零
    stored = store.get(window_id)
    if stored is not None:
        try:
            ratio = float(stored)
        except (TypeError, ValueError):
            ratio = 0.5
    geometry = _as_rect(_pick(data, "geometry", "rect", "bounds",
                              default={"x": 0, "y": 0,
                                       "width": 0, "height": 0}))
    store[window_id] = ratio
    left, right = _split_panes(geometry, ratio)
    return {
        "action": action,
        "window_id": window_id,
        "split_ratio": ratio,
        "geometry": geometry,
        "panes": {"left": left, "right": right},
        "store": store,
    }


# ---------------------------------------------------------------------------
# 修复点 6：状态按窗口标识
# ---------------------------------------------------------------------------

def snp_window_identity(payload=None, **kwargs):
    """把任意窗口描述归一成稳定 window_id，并以其为键重建状态表。

    旧实现以句柄 / 索引等易失标识为键，窗口重建后状态丢失。这里优先使用
    持久 window_id，缺失时退化为 pid:title 组合键，最后才生成匿名标识。
    """
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif payload is None:
        data = dict(kwargs)
    else:
        data = {"window_id": str(payload)}
        data.update(kwargs)

    window_id = _window_id_of(data)

    windows = data.get("windows")
    old_store = _pick(data, "store", "state", default=None)
    if not isinstance(old_store, dict):
        old_store = {}

    store = {}
    if isinstance(windows, list):
        for index, raw in enumerate(windows):
            if not isinstance(raw, dict):
                continue
            wid = _window_id_of(raw)
            entry = {}
            for key in ("snap_edge", "restore_snapshot", "split_ratio",
                        "state", "workspace_id", "screen_id"):
                if key in raw:
                    entry[key] = raw[key]
            # 保留旧表中以稳定标识记录的状态
            if wid in old_store and isinstance(old_store[wid], dict):
                merged = dict(old_store[wid])
                merged.update(entry)
                entry = merged
            store[wid] = entry
    else:
        for key, value in old_store.items():
            store[str(key)] = value

    return {
        "window_id": window_id,
        "key": window_id,
        "stable": True,
        "store": store,
    }


# ---------------------------------------------------------------------------
# 流水线：load / build / render / validate / metrics / audit /
#         fallback / determinism / replay
# ---------------------------------------------------------------------------

def load_snaplayout(payload=None, **kwargs):
    """从 dict / JSON 字符串 / JSON 文件路径加载并规范化布局。"""
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
        raw = data
    elif isinstance(payload, str):
        text = payload
        if os.path.isfile(payload):
            with open(payload, "r", encoding="utf-8") as handle:
                text = handle.read()
        try:
            raw = json.loads(text)
        except (ValueError, OSError):
            raw = {}
        if isinstance(raw, dict):
            raw.update(kwargs)
    else:
        raw = dict(kwargs)
    return normalize_layout(raw)


def build_snaplayout(payload=None, **kwargs):
    """根据布局描述计算每个窗口的吸附目标矩形（基于 workarea）。"""
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    else:
        data = dict(kwargs)
    layout = normalize_layout(data)

    built_windows = []
    for window in layout["windows"]:
        screen = get_screen(layout, window["screen_id"])
        entry = dict(window)
        edge = window.get("snap_edge")
        if edge in EDGES:
            target = _snap_rect(screen["workarea"], edge)
            entry["target_rect"] = target
            entry["geometry"] = target
        else:
            entry["target_rect"] = dict(window["geometry"])
        # 分栏比例独立保留，并随当前几何重算像素宽度
        if window.get("split_ratio") is not None:
            left, right = _split_panes(entry["geometry"],
                                       window["split_ratio"])
            entry["panes"] = {"left": left, "right": right}
        built_windows.append(entry)

    layout["windows"] = built_windows
    layout["built"] = True
    return layout


def render_snaplayout(payload=None, **kwargs):
    """把布局渲染成与平台无关的窗口操作指令序列。"""
    if isinstance(payload, dict) and payload.get("version") == SCHEMA_VERSION \
            and "screens" in payload and "windows" in payload:
        layout = payload
    else:
        layout = build_snaplayout(payload, **kwargs)

    commands = []
    for window in layout["windows"]:
        rect = window.get("target_rect") or window["geometry"]
        commands.append({
            "op": "move_resize",
            "window_id": window["window_id"],
            "rect": dict(rect),
            "workspace_id": window["workspace_id"],
            "screen_id": window["screen_id"],
        })
        if window.get("split_ratio") is not None:
            commands.append({
                "op": "apply_split",
                "window_id": window["window_id"],
                "split_ratio": window["split_ratio"],
            })
    return {
        "commands": commands,
        "window_count": len(commands),
        "layout_version": layout["version"],
    }


def validate_snaplayout(payload=None, **kwargs):
    """结构与几何校验，返回问题清单而不是抛异常。"""
    if isinstance(payload, dict) and "screens" in payload \
            and "windows" in payload:
        layout = payload
    else:
        layout = normalize_layout(
            payload if isinstance(payload, dict) else kwargs)

    issues = []
    if not layout["screens"]:
        issues.append({"code": "no_screen", "message": "缺少屏幕定义"})

    seen_ids = set()
    for window in layout["windows"]:
        wid = window["window_id"]
        if wid in seen_ids:
            issues.append({"code": "duplicate_window_id",
                           "window_id": wid,
                           "message": "窗口标识重复"})
        seen_ids.add(wid)

        geometry = window["geometry"]
        if geometry["width"] <= 0 or geometry["height"] <= 0:
            issues.append({"code": "bad_geometry",
                           "window_id": wid,
                           "message": "窗口几何尺寸非法"})

        ratio = window.get("split_ratio")
        if ratio is not None and not (0.0 <= ratio <= 1.0):
            issues.append({"code": "bad_split_ratio",
                           "window_id": wid,
                           "message": "分栏比例超出 [0,1]"})

        screen = get_screen(layout, window["screen_id"])
        if screen is None:
            issues.append({"code": "unknown_screen",
                           "window_id": wid,
                           "message": "窗口引用了未知屏幕"})
            continue
        if not rect_contains(screen["bounds"], geometry):
            issues.append({"code": "outside_bounds",
                           "window_id": wid,
                           "message": "窗口超出屏幕 bounds"})
        if window.get("snap_edge") in EDGES \
                and not rect_contains(screen["workarea"], geometry):
            issues.append({"code": "outside_workarea",
                           "window_id": wid,
                           "message": "吸附窗口超出 workarea"})

    return {
        "valid": not issues,
        "issues": issues,
        "window_count": len(layout["windows"]),
        "screen_count": len(layout["screens"]),
    }


def metrics_snaplayout(payload=None, **kwargs):
    """布局度量：吸附占比、各边使用情况、分栏比例统计等。"""
    if isinstance(payload, dict) and "screens" in payload \
            and "windows" in payload:
        layout = payload
    else:
        layout = build_snaplayout(payload, **kwargs)

    windows = layout["windows"]
    total = len(windows)
    snapped = [w for w in windows if w.get("snap_edge") in EDGES]
    maximized = [w for w in windows if w.get("state") == "maximized"]
    minimized = [w for w in windows if w.get("state") == "minimized"]
    split = [w for w in windows if w.get("split_ratio") is not None]

    edge_counts = {edge: 0 for edge in EDGES}
    for window in snapped:
        edge_counts[window["snap_edge"]] += 1

    workspaces = {}
    for window in windows:
        workspaces.setdefault(window["workspace_id"], 0)
        workspaces[window["workspace_id"]] += 1

    return {
        "window_count": total,
        "snapped_count": len(snapped),
        "snapped_ratio": (len(snapped) / total) if total else 0.0,
        "maximized_count": len(maximized),
        "minimized_count": len(minimized),
        "split_count": len(split),
        "edge_counts": edge_counts,
        "workspace_counts": workspaces,
        "screen_count": len(layout["screens"]),
    }


def audit_snaplayout(payload=None, **kwargs):
    """综合审计：结构校验 + 度量 + 六个修复点对应的专项检查。"""
    layout = build_snaplayout(payload, **kwargs)
    validation = validate_snaplayout(layout)
    metrics = metrics_snaplayout(layout)

    findings = list(validation["issues"])

    seen = set()
    for window in layout["windows"]:
        wid = window["window_id"]
        if wid in seen:
            findings.append({"code": "identity_not_stable",
                             "window_id": wid,
                             "message": "窗口标识不稳定，状态可能串号"})
        seen.add(wid)
        if window.get("snap_edge") in EDGES \
                and window.get("restore_snapshot") is None:
            findings.append({"code": "missing_size_snapshot",
                             "window_id": wid,
                             "message": "吸附窗口缺少还原尺寸快照"})
        ratio = window.get("split_ratio")
        if ratio is not None and not (0.0 <= ratio <= 1.0):
            findings.append({"code": "split_ratio_not_independent",
                             "window_id": wid,
                             "message": "分栏比例未归一化，无法独立于尺寸"})

    return {
        "ok": not findings,
        "valid": validation["valid"],
        "findings": findings,
        "metrics": metrics,
        "window_count": metrics["window_count"],
    }


def fallback_snaplayout(payload=None, **kwargs):
    """校验失败时退回到安全的浮动布局，保证窗口至少可见、不越界。"""
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    else:
        data = dict(kwargs)

    layout = build_snaplayout(data)
    validation = validate_snaplayout(layout)
    if validation["valid"]:
        layout["fallback_used"] = False
        return layout

    safe_windows = []
    for window in layout["windows"]:
        screen = get_screen(layout, window["screen_id"])
        workarea = screen["workarea"]
        geometry = dict(window["geometry"])
        width = min(geometry["width"], workarea["width"])
        height = min(geometry["height"], workarea["height"])
        if width <= 0:
            width = workarea["width"]
        if height <= 0:
            height = workarea["height"]
        geometry["width"] = width
        geometry["height"] = height
        geometry["x"] = workarea["x"]
        geometry["y"] = workarea["y"]
        safe = dict(window)
        safe["geometry"] = geometry
        safe["target_rect"] = dict(geometry)
        safe["snap_edge"] = None
        safe["state"] = "normal"
        safe_windows.append(safe)

    layout["windows"] = safe_windows
    layout["fallback_used"] = True
    layout["fallback_reasons"] = validation["issues"]
    return layout


def determinism_snaplayout(payload=None, **kwargs):
    """同一输入多次构建必须得到完全一致的结果。"""
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    else:
        data = dict(kwargs)

    first = build_snaplayout(data)
    second = build_snaplayout(data)
    first_text = json.dumps(first, sort_keys=True, ensure_ascii=False)
    second_text = json.dumps(second, sort_keys=True, ensure_ascii=False)
    return {
        "deterministic": first_text == second_text,
        "identical": first_text == second_text,
        "runs": 2,
        "layout": first,
        "fingerprint": first_text,
    }


def replay_snaplayout(payload=None, **kwargs):
    """事件溯源：按顺序回放窗口事件，重建最终布局与状态。

    支持的事件类型：create / move / resize / snap / restore /
    set_split_ratio / switch_workspace / minimize / maximize。
    """
    if isinstance(payload, dict):
        data = dict(payload)
        data.update(kwargs)
    elif isinstance(payload, list):
        data = {"events": payload}
    else:
        data = dict(kwargs)

    events = data.get("events")
    if not isinstance(events, list):
        events = []
    screen = normalize_screen(data, 0)

    windows = {}
    order = []
    snapshots = {}
    split_store = {}
    workspace = screen["workspace_id"]

    def _ensure(event):
        wid = str(_pick(event, "window_id", "id", "win_id",
                        default="win:anonymous"))
        if wid not in windows:
            windows[wid] = {
                "window_id": wid,
                "screen_id": screen["id"],
                "workspace_id": workspace,
                "geometry": {"x": 100.0, "y": 100.0,
                             "width": 800.0, "height": 600.0},
                "state": "normal",
                "snap_edge": None,
                "restore_snapshot": None,
                "split_ratio": None,
            }
            order.append(wid)
        return wid

    for event in events:
        if not isinstance(event, dict):
            continue
        etype = str(event.get("type", event.get("event", "noop")))
        wid = _ensure(event)
        window = windows[wid]

        if etype == "create":
            geometry = _pick(event, "geometry", "rect", default=None)
            if geometry is not None:
                window["geometry"] = _as_rect(geometry)
            window["workspace_id"] = str(_pick(
                event, "workspace_id", "workspace",
                default=window["workspace_id"]))
        elif etype in ("move", "resize"):
            geometry = _pick(event, "geometry", "rect", default=None)
            if geometry is not None:
                window["geometry"] = _as_rect(geometry)
        elif etype == "snap":
            # 进入吸附前先存尺寸快照（修复点 4）
            snapshots[wid] = {
                "window_id": wid,
                "geometry": dict(window["geometry"]),
                "state": window["state"],
            }
            edge = str(event.get("edge", event.get("snap_edge", "left")))
            window["snap_edge"] = edge
            if edge in EDGES:
                window["geometry"] = _snap_rect(screen["workarea"], edge)
            window["restore_snapshot"] = snapshots[wid]
        elif etype == "restore":
            snapshot = snapshots.get(wid)
            if snapshot is not None:
                window["geometry"] = _as_rect(snapshot["geometry"])
                window["state"] = "normal"
            window["snap_edge"] = None
        elif etype == "set_split_ratio":
            ratio = min(1.0, max(0.0, _num(event.get("split_ratio",
                                                      event.get("ratio", 0.5)),
                                           0.5)))
            split_store[wid] = ratio
            window["split_ratio"] = ratio
        elif etype == "switch_workspace":
            workspace = str(_pick(event, "to_workspace", "target",
                                  default=workspace))
            window["workspace_id"] = workspace
        elif etype == "minimize":
            window["state"] = "minimized"
        elif etype == "maximize":
            window["state"] = "maximized"
        # 其余事件忽略，保证前向兼容

    final_layout = {
        "version": SCHEMA_VERSION,
        "screens": [screen],
        "windows": [windows[wid] for wid in order],
    }
    return {
        "events_replayed": len(events),
        "layout": final_layout,
        "snapshots": snapshots,
        "split_store": split_store,
        "workspace_id": workspace,
    }
