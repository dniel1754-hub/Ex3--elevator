"""Elevator motion models (MicroPython-compatible).

Units: floors, seconds, floors/s, floors/s^2.

``KinematicMotionModel`` implements the class-contract physics:

    d_crit = v^2 / a
    T(0)   = 0
    T(d)   = d / v + v / a        if d >= d_crit   (trapezoidal profile)
    T(d)   = 2 * sqrt(d / a)      if d <  d_crit   (triangular profile)

Besides the closed-form ``travel_time`` every model can ``plan`` a leg that
starts *while the car is already moving* (initial velocity ``u0``).  This is
what lets the simulator and the allocator re-target a moving car to a newly
inserted stop that is still reachable (stopping distance permitting).
"""

import math

EPS = 1e-9


class MotionSegment(object):
    """One movement leg that ends at rest on ``target``.

    The leg is stored as a list of constant-acceleration phases expressed in a
    1-D coordinate ``s`` along ``direction`` (``s = 0`` at ``p0``)::

        phase = (t_start, s_start, v_start, accel)
    """

    __slots__ = ("p0", "target", "direction", "duration", "_phases")

    def __init__(self, p0, target, direction, duration, phases):
        self.p0 = p0
        self.target = target
        self.direction = direction
        self.duration = duration
        self._phases = phases

    def _phase_at(self, t):
        ph = self._phases
        idx = 0
        n = len(ph)
        while idx + 1 < n and ph[idx + 1][0] <= t:
            idx += 1
        return ph[idx]

    def position(self, t):
        """Absolute (float) floor position ``t`` seconds after the leg start."""
        if t <= 0.0:
            return float(self.p0)
        if not self._phases or t >= self.duration:
            return float(self.target)
        t0, s0, v0, acc = self._phase_at(t)
        dt = t - t0
        s = s0 + v0 * dt + 0.5 * acc * dt * dt
        return self.p0 + self.direction * s

    def velocity(self, t):
        """Signed velocity (floors/s) ``t`` seconds after the leg start."""
        if t <= 0.0:
            if not self._phases:
                return 0.0
            return self.direction * self._phases[0][2]
        if t >= self.duration or not self._phases:
            return 0.0
        t0, s0, v0, acc = self._phase_at(t)
        return self.direction * (v0 + acc * (t - t0))

    def to_dict(self):
        return {
            "p0": self.p0,
            "target": self.target,
            "direction": self.direction,
            "duration": self.duration,
            "phases": [list(p) for p in self._phases],
        }


class MotionModel(object):
    """Interface for all motion models."""

    __slots__ = ()

    kind = "abstract"

    def travel_time(self, distance):
        raise NotImplementedError()

    def travel_time_between(self, f1, f2):
        return self.travel_time(abs(f2 - f1))

    def stopping_distance(self, speed):
        """Distance (floors) needed to stop from ``|speed|``."""
        raise NotImplementedError()

    def plan(self, p0, u0, target):
        """Return a :class:`MotionSegment` from position ``p0`` with signed
        velocity ``u0`` that ends at rest on ``target``."""
        raise NotImplementedError()

    def position_at(self, start_floor, end_floor, elapsed_s):
        """Position of a car that left ``start_floor`` at rest ``elapsed_s``
        seconds ago heading for ``end_floor`` (used by GUI interpolation)."""
        return self.plan(float(start_floor), 0.0, end_floor).position(elapsed_s)

    def can_stop_at(self, pos, vel, floor):
        """True if a car at ``pos`` with signed velocity ``vel`` can still
        come to rest exactly on ``floor`` without reversing."""
        if abs(vel) < EPS:
            return True
        diff = floor - pos
        if diff * vel < -EPS:
            return False
        return abs(diff) + 1e-7 >= self.stopping_distance(abs(vel))

    def to_dict(self):
        raise NotImplementedError()


class KinematicMotionModel(MotionModel):
    """Symmetric acceleration ``a`` and max speed ``v`` (contract standard)."""

    __slots__ = ("v", "a")

    kind = "kinematic"

    def __init__(self, max_speed, acceleration):
        if max_speed <= 0 or acceleration <= 0:
            raise ValueError("speed and acceleration must be > 0")
        self.v = float(max_speed)
        self.a = float(acceleration)

    def critical_distance(self):
        return self.v * self.v / self.a

    def travel_time(self, distance):
        d = abs(distance)
        if d <= EPS:
            return 0.0
        v = self.v
        a = self.a
        if d >= v * v / a:
            return d / v + v / a
        return 2.0 * math.sqrt(d / a)

    def stopping_distance(self, speed):
        return speed * speed / (2.0 * self.a)

    def _rest_phases(self, t, s, u, dist, sign, phases):
        """Append accel/cruise/decel phases covering ``dist`` (>=0) starting
        with along-axis speed ``u`` (>=0) and moving in ``sign``.
        Returns the end time."""
        v = self.v
        a = self.a
        if u > v:
            u = v
        if dist <= EPS and u <= EPS:
            return t
        d_acc = (v * v - u * u) / (2.0 * a)
        d_dec = v * v / (2.0 * a)
        if d_acc + d_dec <= dist:
            t1 = (v - u) / a
            t2 = (dist - d_acc - d_dec) / v
            t3 = v / a
            if t1 > EPS:
                phases.append((t, s, sign * u, sign * a))
                t += t1
                s += sign * d_acc
            if t2 > EPS:
                phases.append((t, s, sign * v, 0.0))
                t += t2
                s += sign * (dist - d_acc - d_dec)
            phases.append((t, s, sign * v, -sign * a))
            t += t3
        else:
            vp2 = a * dist + 0.5 * u * u
            vp = math.sqrt(vp2) if vp2 > 0 else 0.0
            if vp < u:
                vp = u
            t1 = (vp - u) / a
            t3 = vp / a
            if t1 > EPS:
                phases.append((t, s, sign * u, sign * a))
                t += t1
                s += sign * (vp * vp - u * u) / (2.0 * a)
            phases.append((t, s, sign * vp, -sign * a))
            t += t3
        return t

    def plan(self, p0, u0, target):
        p0 = float(p0)
        diff = target - p0
        if abs(diff) <= EPS and abs(u0) <= EPS:
            return MotionSegment(p0, target, 1, 0.0, [])
        direction = 1 if diff >= 0 else -1
        if abs(diff) <= EPS:
            direction = 1 if u0 >= 0 else -1
        dist = abs(diff)
        a = self.a
        u = u0 * direction  # along-axis component
        phases = []
        t = 0.0
        s = 0.0
        if u < -EPS:
            # moving away from the target: brake to rest first
            td = -u / a
            phases.append((t, s, u, a))
            s += -(u * u) / (2.0 * a)
            t += td
            u = 0.0
        elif u * u / (2.0 * a) > dist + 1e-7:
            # cannot stop in time: brake, then come back
            td = u / a
            phases.append((t, s, u, -a))
            s += u * u / (2.0 * a)
            t += td
            u = 0.0
        rem = dist - s
        sign = 1 if rem >= 0 else -1
        t = self._rest_phases(t, s, max(0.0, u), abs(rem), sign, phases)
        return MotionSegment(p0, target, direction, t, phases)

    def to_dict(self):
        return {"kind": self.kind, "max_speed_floors_per_s": self.v,
                "acceleration_floors_per_s2": self.a}


class SimpleLinearMotionModel(MotionModel):
    """Fallback model for non-contract JSONs: constant speed plus optional
    start / stop delays (e.g. Ariel ``_speed``, ``_startTime``, ``_stopTime``)."""

    __slots__ = ("speed", "start_delay_s", "stop_delay_s")

    kind = "linear"

    def __init__(self, speed, start_delay_s=0.0, stop_delay_s=0.0):
        if speed <= 0:
            raise ValueError("speed must be > 0")
        self.speed = float(speed)
        self.start_delay_s = float(start_delay_s)
        self.stop_delay_s = float(stop_delay_s)

    def travel_time(self, distance):
        d = abs(distance)
        if d <= EPS:
            return 0.0
        return self.start_delay_s + d / self.speed + self.stop_delay_s

    def stopping_distance(self, speed):
        return 0.0

    def plan(self, p0, u0, target):
        p0 = float(p0)
        diff = target - p0
        if abs(diff) <= EPS:
            return MotionSegment(p0, target, 1, 0.0, [])
        direction = 1 if diff > 0 else -1
        dist = abs(diff)
        phases = []
        t = 0.0
        moving_toward = u0 * direction > EPS
        if not moving_toward and self.start_delay_s > 0:
            phases.append((t, 0.0, 0.0, 0.0))
            t += self.start_delay_s
        phases.append((t, 0.0, self.speed, 0.0))
        t += dist / self.speed
        if self.stop_delay_s > 0:
            phases.append((t, dist, 0.0, 0.0))
            t += self.stop_delay_s
        return MotionSegment(p0, target, direction, t, phases)

    def to_dict(self):
        return {"kind": self.kind, "speed_floors_per_s": self.speed,
                "start_delay_s": self.start_delay_s, "stop_delay_s": self.stop_delay_s}


def motion_from_dict(d):
    """Rebuild a motion model from :meth:`MotionModel.to_dict` output."""
    if d.get("kind") == "linear":
        return SimpleLinearMotionModel(d["speed_floors_per_s"], d.get("start_delay_s", 0.0),
                                       d.get("stop_delay_s", 0.0))
    return KinematicMotionModel(d["max_speed_floors_per_s"], d["acceleration_floors_per_s2"])
