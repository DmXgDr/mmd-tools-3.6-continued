"""Write clamped shape-key weights as sparse, linearly interpolated VMD keys."""
import math


def _linear_limits(points, curve, start, end, low, high):
    frames = {start, end}
    for (a, x), (b, y) in zip(points, points[1:]):
        if a > end or b < start:
            continue
        for level in (low, high):
            if min(x, y) < level < max(x, y):
                crossing = a + (level - x) * (b - a) / (y - x)
                frames.update(f for f in (math.floor(crossing), math.ceil(crossing)) if start <= f <= end)
    frames.update(t for t, _ in points if start <= t <= end)
    return [(f, max(low, min(high, curve.evaluate(f)))) for f in sorted(frames)]


def _compress(samples, tolerance):
    """The slope to each accepted endpoint stays inside all previous error bounds."""
    anchor = previous = samples[0]
    yield anchor
    low, high = -math.inf, math.inf
    for frame, value in samples[1:]:
        delta = frame - anchor[0]
        slope = (value - anchor[1]) / delta
        if not low <= slope <= high:
            yield previous
            anchor = previous
            delta = frame - anchor[0]
            slope = (value - anchor[1]) / delta
            low, high = -math.inf, math.inf
        low = max(low, slope - tolerance / delta)
        high = min(high, slope + tolerance / delta)
        previous = frame, value
    if previous != anchor:
        yield previous


def limited_weights(curve, key, start, end):
    """Return None to retain the normal exporter for an unaffected channel."""
    keys = curve.keyframe_points
    samples = curve.sampled_points
    points = [(p.co.x, p.co.y) for p in (keys or samples)]
    if not points:
        return None
    low, high = key.slider_min, key.slider_max
    modifiers = any(not m.mute and m.is_valid for m in curve.modifiers)
    last = max(start, math.ceil(points[-1][0]))
    if math.isfinite(end) and (modifiers or curve.extrapolation == 'LINEAR'):
        last = end
    last = min(last, end)
    integral_linear = (bool(keys) and not modifiers and curve.extrapolation == 'CONSTANT' and
                       all(t.is_integer() for t, _ in points) and
                       all(p.interpolation == 'LINEAR' for p in list(keys)[:-1]))
    if integral_linear:
        if not samples and all(low <= value <= high for _, value in points):
            return None
        weights = _linear_limits([(int(t), v) for t, v in points], curve, start, last, low, high)
    else:
        # Fast path for ordinary Beziers wholly inside the slider range.
        if (not modifiers and keys and curve.extrapolation == 'CONSTANT'
                and all(low <= v <= high for _, v in points)
                and all(p.interpolation in {'LINEAR', 'CONSTANT', 'BEZIER'} for p in keys)
                and all(low <= p.handle_right.y <= high and low <= q.handle_left.y <= high
                        for p, q in zip(keys, list(keys)[1:]) if p.interpolation == 'BEZIER')):
            return None
        weights = []
        affected = modifiers or bool(samples)
        # Preserve original edit points outside clipped holds.
        anchors = {round(t) for t, _ in points} if keys else set()
        segment = []
        for f in range(start, last + 1):
            raw = curve.evaluate(f)
            value = max(low, min(high, raw))
            affected |= value != raw
            segment.append((f, value))
            if f == last or (f in anchors and len(segment) > 1):
                reduced = list(_compress(segment, 0.0001))
                weights.extend(reduced[1:] if weights else reduced)
                segment = [(f, value)]
        if not affected:
            return None
    # Keep the first and last key of a clipped hold, including single-frame cuts.
    return [p for i, p in enumerate(weights) if not
            (0 < i < len(weights) - 1 and (modifiers or p[1] in (low, high))
             and weights[i-1][1] == p[1] == weights[i+1][1])]
