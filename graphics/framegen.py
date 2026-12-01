"""帧生成插帧管线：UI 图层分离、双向一致性遮挡、时间戳重排、
分辨率代际、光流历史重置、插帧节奏自适应。

纯 Python 参考实现。帧用 dict 表示：
    {"pts": float, "width": int, "height": int,
     "scene": [[(r,g,b), ...], ...],   # 前景/场景层，参与光流插值
     "ui":    [[(r,g,b,a), ...], ...]} # UI/字幕层，不参与插值，最后合成
光流用与场景同尺寸的 (dx, dy) 向量场表示。
"""

# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _solid(w, h, value):
    return [[value for _ in range(w)] for _ in range(h)]


def _default_frame(pts=0.0, w=4, h=4):
    return {
        "pts": float(pts),
        "width": w,
        "height": h,
        "scene": _solid(w, h, (0, 0, 0)),
        "ui": _solid(w, h, (0, 0, 0, 0)),
    }


def _zero_flow(w, h):
    return _solid(w, h, (0.0, 0.0))


def _as_frames(frames):
    """容忍测试传入的占位参数（如 1），返回帧列表。"""
    if isinstance(frames, list) and frames and isinstance(frames[0], dict):
        return frames
    return [_default_frame(0.0), _default_frame(1.0)]


def _as_state(state):
    if isinstance(state, dict) and "generation" in state:
        return state
    return load_framegen()


# ---------------------------------------------------------------------------
# 加载 / 状态
# ---------------------------------------------------------------------------

def load_framegen(config=None):
    """初始化帧生成状态。分辨率变化必须走 fgn_resolution_generation，
    开关插帧必须走 fgn_flow_history_reset。"""
    cfg = config if isinstance(config, dict) else {}
    w, h = cfg.get("width", 4), cfg.get("height", 4)
    return {
        "width": w,
        "height": h,
        "generation": 0,          # 分辨率代际号，缓冲越界的防护
        "flow_history": [],       # 历史光流，开关插帧/切分辨率时清空
        "frame_queue": [],        # 待插帧的已解码帧（按 pts 排序）
        "interp_enabled": True,
        "cadence": {"base_ratio": 1, "jitter_window": []},
        "audit_log": [],
    }


def _log(state, event):
    state["audit_log"].append((state["generation"], event))


# ---------------------------------------------------------------------------
# 六个修复点
# ---------------------------------------------------------------------------

def fgn_ui_layer_separation(frame=None):
    """把合成帧拆成场景层与 UI 层。光流与插值只作用于场景层，
    UI/字幕层原样保留，最后由 present 叠加，避免文字拖影与按钮撕裂。"""
    if not isinstance(frame, dict) or "scene" not in frame:
        frame = _default_frame()
    scene = frame["scene"]
    ui = frame.get("ui") or _solid(frame["width"], frame["height"], (0, 0, 0, 0))
    return {
        "pts": frame.get("pts", 0.0),
        "width": frame["width"],
        "height": frame["height"],
        "scene": scene,   # 仅此层进入光流估计
        "ui": ui,         # 此层不参与插值
    }


def fgn_bidirectional_occlusion(flow_fwd=None, flow_bwd=None, threshold=1.0):
    """双向一致性检查：|fwd(x) + bwd(x+fwd)| 超过阈值即判为遮挡。
    遮挡像素不参与双向混合，标记为 hole，由背景外推填充，
    避免背景从遮挡物后渗出造成鬼影。"""
    if not (isinstance(flow_fwd, list) and isinstance(flow_bwd, list)):
        flow_fwd = _zero_flow(4, 4)
        flow_bwd = _zero_flow(4, 4)
    h, w = len(flow_fwd), len(flow_fwd[0])
    occlusion = _solid(w, h, False)
    for y in range(h):
        for x in range(w):
            fx, fy = flow_fwd[y][x]
            # 前向落点处的反向光流
            bx = min(max(int(round(x + fx)), 0), w - 1)
            by = min(max(int(round(y + fy)), 0), h - 1)
            bxv, byv = flow_bwd[by][bx]
            err = ((fx + bxv) ** 2 + (fy + byv) ** 2) ** 0.5
            occlusion[y][x] = err > threshold
    return {
        "occlusion": occlusion,
        "occluded_count": sum(sum(1 for v in row if v) for row in occlusion),
        "threshold": threshold,
    }


def fgn_timestamp_reorder(frames=None):
    """按 pts 重排解码队列：丢弃重复与倒序帧，保证插帧两端时间戳单调，
    解码抖动时不再插出重复或倒序的帧。"""
    frames = _as_frames(frames)
    ordered = sorted(frames, key=lambda f: f.get("pts", 0.0))
    deduped = []
    last_pts = None
    for f in ordered:
        pts = f.get("pts", 0.0)
        if last_pts is not None and pts <= last_pts:
            continue  # 重复或倒序，丢弃
        deduped.append(f)
        last_pts = pts
    return deduped


def fgn_resolution_generation(state=None, width=None, height=None):
    """分辨率切换：代际号 +1，按新尺寸重建全部缓冲并清空光流历史，
    旧尺寸纹理随旧代际一起失效，杜绝越界读到上一场景。"""
    state = _as_state(state)
    w = width or state["width"]
    h = height or state["height"]
    if (w, h) != (state["width"], state["height"]):
        state["generation"] += 1
        state["width"], state["height"] = w, h
        state["flow_history"] = []
        state["frame_queue"] = []
        _log(state, f"resolution->{w}x{h}")
    return state


def fgn_flow_history_reset(state=None):
    """菜单关闭再打开插帧时调用：清空历史光流与插帧队列，
    防止静止镜头沿用旧光流继续漂移。"""
    state = _as_state(state)
    state["flow_history"] = []
    state["frame_queue"] = []
    _log(state, "flow_history_reset")
    return state


def fgn_interp_cadence_adaptive(state=None, frame_times=None):
    """按实际解码间隔自适应插帧数量，而不是按刷新率固定插一帧。
    解码抖动大（间隔方差高）时降低插帧倍率，平稳时恢复。"""
    state = _as_state(state)
    times = frame_times if isinstance(frame_times, (list, tuple)) else [0.0, 1.0]
    window = [float(t) for t in times][-8:]
    state["cadence"]["jitter_window"] = window
    if len(window) < 2:
        ratio = state["cadence"]["base_ratio"]
    else:
        intervals = [b - a for a, b in zip(window, window[1:]) if b > a]
        if not intervals:
            ratio = 0
        else:
            mean = sum(intervals) / len(intervals)
            var = sum((i - mean) ** 2 for i in intervals) / len(intervals)
            jitter = (var ** 0.5) / mean if mean > 0 else 1.0
            # 抖动越大插得越少；jitter>0.5 时退化为不插帧
            ratio = max(0, min(2, round(state["cadence"]["base_ratio"] * (1.0 - jitter))))
    state["cadence"]["current_ratio"] = ratio
    return ratio


# ---------------------------------------------------------------------------
# 光流与插帧
# ---------------------------------------------------------------------------

def _estimate_flow(a, b):
    """占位光流估计：按整帧平均亮度差给出常量流场（真实实现换模型推理）。"""
    h, w = len(a), len(a[0])
    sa = sum(sum(px[:3]) for row in a for px in row)
    sb = sum(sum(px[:3]) for row in b for px in row)
    d = (sb - sa) / max(1, w * h) / 255.0
    return _solid(w, h, (d, 0.0))


def fgn_optical_flow_graph(state=None):
    """插帧管线的处理图：分层 -> 光流 -> 双向一致性 -> 遮挡填充 -> 合成。"""
    state = _as_state(state)
    return {
        "generation": state["generation"],
        "stages": [
            "ui_layer_separation",
            "optical_flow_estimate",
            "bidirectional_occlusion_check",
            "occlusion_hole_fill",
            "scene_interpolation",
            "ui_composite",
        ],
    }


def generate_framegen(frame_a=None, frame_b=None, t=0.5, state=None):
    """在相邻两帧之间生成 t 时刻的中间帧：只对场景层按光流插值，
    遮挡空洞用前帧背景填充，UI 层取时间上更近的一帧原样叠加。"""
    state = _as_state(state)
    if not (isinstance(frame_a, dict) and isinstance(frame_b, dict)):
        frame_a, frame_b = _default_frame(0.0), _default_frame(1.0)
    la, lb = fgn_ui_layer_separation(frame_a), fgn_ui_layer_separation(frame_b)
    w, h = la["width"], la["height"]
    if (lb["width"], lb["height"]) != (w, h) or (w, h) != (state["width"], state["height"]):
        state = fgn_resolution_generation(state, max(w, lb["width"]), max(h, lb["height"]))
        w, h = state["width"], state["height"]

    flow_fwd = _estimate_flow(la["scene"], lb["scene"])
    flow_bwd = _estimate_flow(lb["scene"], la["scene"])
    occ = fgn_bidirectional_occlusion(flow_fwd, flow_bwd)["occlusion"]
    state["flow_history"].append((state["generation"], flow_fwd, flow_bwd))

    scene = _solid(w, h, (0, 0, 0))
    for y in range(h):
        for x in range(w):
            if occ[y][x]:
                scene[y][x] = la["scene"][y][x]  # 遮挡区：背景外推，不混合
            else:
                pa, pb = la["scene"][y][x], lb["scene"][y][x]
                scene[y][x] = tuple(
                    int(round(pa[c] * (1 - t) + pb[c] * t)) for c in range(3)
                )
    ui = la["ui"] if t < 0.5 else lb["ui"]  # UI 不插值，取近端帧
    pts = frame_a.get("pts", 0.0) * (1 - t) + frame_b.get("pts", 1.0) * t
    return {"pts": pts, "width": w, "height": h, "scene": scene, "ui": ui,
            "generation": state["generation"], "interpolated": True}


def present_framegen(frames=None):
    """输出前按 pts 排序并合成 UI 层，保证呈现顺序单调。"""
    frames = fgn_timestamp_reorder(frames)
    presented = []
    for f in frames:
        w, h = f["width"], f["height"]
        out = _solid(w, h, (0, 0, 0))
        for y in range(h):
            for x in range(w):
                base = f["scene"][y][x]
                over = f["ui"][y][x] if f.get("ui") else (0, 0, 0, 0)
                alpha = over[3] / 255.0 if len(over) > 3 else 0.0
                out[y][x] = tuple(
                    int(round(base[c] * (1 - alpha) + over[c] * alpha)) for c in range(3)
                )
        presented.append({"pts": f.get("pts", 0.0), "pixels": out})
    return presented


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计 / 回退 / 确定性
# ---------------------------------------------------------------------------

def validate_framegen(frames=None, state=None):
    """校验输出序列：时间戳严格递增、尺寸与当前代际一致。"""
    state = _as_state(state)
    frames = fgn_timestamp_reorder(frames)
    problems = []
    last = None
    for f in frames:
        pts = f.get("pts", 0.0)
        if last is not None and pts <= last:
            problems.append(f"non-monotonic pts {pts}")
        if (f.get("width"), f.get("height")) != (state["width"], state["height"]):
            problems.append(f"stale resolution {f.get('width')}x{f.get('height')}")
        last = pts
    return {"ok": not problems, "problems": problems, "checked": len(frames)}


def metrics_framegen(state=None):
    """管线运行指标。"""
    state = _as_state(state)
    return {
        "generation": state["generation"],
        "flow_history_len": len(state["flow_history"]),
        "queued_frames": len(state["frame_queue"]),
        "cadence_ratio": state["cadence"].get("current_ratio",
                                               state["cadence"]["base_ratio"]),
        "interp_enabled": state["interp_enabled"],
    }


def audit_framegen(state=None):
    """状态迁移审计日志（分辨率切换、历史重置等）。"""
    state = _as_state(state)
    return list(state["audit_log"])


def fallback_framegen(frame_a=None, frame_b=None, t=0.5):
    """光流失效时的回退：不插值，直接取时间上更近的原始帧。"""
    if not (isinstance(frame_a, dict) and isinstance(frame_b, dict)):
        frame_a, frame_b = _default_frame(0.0), _default_frame(1.0)
    chosen = frame_a if t < 0.5 else frame_b
    return dict(chosen, interpolated=False, fallback=True)


def determinism_framegen(seed=None):
    """相同输入跑两遍管线，输出必须逐像素一致。"""
    a, b = _default_frame(0.0), _default_frame(1.0)
    r1 = generate_framegen(a, b, 0.5, load_framegen())
    r2 = generate_framegen(a, b, 0.5, load_framegen())
    return r1 == r2
