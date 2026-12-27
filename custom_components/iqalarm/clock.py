"""Alarm time that follows the wall clock but never runs backwards or stands still."""

# Scheduling jitter and small NTP steps are not clock jumps.
_JUMP_SECONDS = 1.0


class AlarmClock:
    """After a backward correction, continue from the last reading at normal speed.

    The engine refuses decreasing times so that expired evidence stays expired.
    Without this offset every alarm deadline would freeze until the corrected
    wall clock had caught up with the wrong one.
    """

    def __init__(self, wall, on_jump=None) -> None:
        self.wall = wall
        self.offset = 0.0
        self.on_jump = on_jump
        self._last_wall: float | None = None

    def now(self) -> float:
        wall = self.wall()
        if self._last_wall is not None and self._last_wall - wall > _JUMP_SECONDS:
            jump = self._last_wall - wall
            self.offset += jump
            if self.on_jump:
                self.on_jump(jump)
        self._last_wall = wall
        return wall + self.offset

    def reset(self, offset: float = 0.0) -> None:
        self.offset = offset
        self._last_wall = None
