#!/usr/bin/env python3
import argparse
import random
import sys
import threading
import time
from collections import deque

# macOS: Quartz event tap (optional import).
try:
    from Quartz import (
        CFMachPortCreateRunLoopSource,
        CFRunLoopAddSource,
        CFRunLoopGetCurrent,
        CFRunLoopRun,
        CGEventCreateMouseEvent,
        CGEventGetFlags,
        CGEventGetIntegerValueField,
        CGEventGetLocation,
        CGEventPost,
        CGEventSetIntegerValueField,
        CGEventTapCreate,
        CGEventTapEnable,
        kCFRunLoopCommonModes,
        kCGEventFlagMaskControl,
        kCGEventFlagMaskShift,
        kCGEventFlagsChanged,
        kCGEventLeftMouseDown,
        kCGEventLeftMouseUp,
        kCGEventSourceUserData,
        kCGEventTapDisabledByTimeout,
        kCGEventTapDisabledByUserInput,
        kCGHIDEventTap,
        kCGMouseButtonLeft,
        kCGMouseEventClickState,
        kCGSessionEventTap,
        kCGHeadInsertEventTap,
        kCGEventTapOptionDefault,
    )

    _HAS_QUARTZ = True
except ImportError:
    _HAS_QUARTZ = False


class RollingCpsCounter:
    def __init__(self, window_seconds: float = 1.0) -> None:
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()

    def add(self, now: float | None = None) -> int:
        if now is None:
            now = time.monotonic()
        with self._lock:
            self._prune(now)
            self._timestamps.append(now)
            return len(self._timestamps)

    def current(self, now: float | None = None) -> int:
        if now is None:
            now = time.monotonic()
        with self._lock:
            self._prune(now)
            return len(self._timestamps)


class DoubleClickInjector:
    def __init__(
        self,
        cps_cap: int,
        base_delay_ms: float,
        jitter_ms: float,
        skip_prob: float,
        activation_window_s: float,
        activation_clicks: int,
        deactivation_clicks: int,
        toggle_cooldown_s: float,
    ) -> None:
        self.cps_cap = cps_cap
        self.base_delay_ms = base_delay_ms
        self.jitter_ms = jitter_ms
        self.skip_prob = min(max(skip_prob, 0.0), 0.8)
        self.enabled = False

        self.cps_counter = RollingCpsCounter(window_seconds=1.0)
        self.physical_counter = RollingCpsCounter(window_seconds=activation_window_s)
        self.synthetic_ids: set[int] = set()
        self.synthetic_ids_lock = threading.Lock()
        self.tap = None

        self.activation_clicks = max(2, activation_clicks)
        self.deactivation_clicks = max(1, min(deactivation_clicks, self.activation_clicks - 1))
        self.injector_active = False

        self._was_toggle_chord_down = False
        self._last_toggle_at = 0.0
        self.toggle_cooldown_s = max(0.05, toggle_cooldown_s)

        self._pynput_mouse: object | None = None
        self._pynput_keyboard: object | None = None
        self._pynput_controller: object | None = None
        self._pynput_click_lock = threading.Lock()
        self._pynput_ctrl_down = False
        self._pynput_shift_down = False
        self._pynput_mod_lock = threading.Lock()

    def _update_injector_activity(self) -> None:
        recent_physical = self.physical_counter.current()
        should_activate = recent_physical >= self.activation_clicks
        should_deactivate = recent_physical <= self.deactivation_clicks

        if not self.injector_active and should_activate:
            self.injector_active = True
        elif self.injector_active and should_deactivate:
            self.injector_active = False

    def _weighted_extras(self) -> int:
        current_cps = self.cps_counter.current()
        headroom = max(0, self.cps_cap - current_cps)

        if headroom <= 0:
            probs = ((0, 1.0),)
        elif headroom >= 8:
            probs = ((0, self.skip_prob * 0.5), (1, 0.15), (2, 0.35), (3, 0.50))
        elif headroom >= 5:
            probs = ((0, self.skip_prob * 0.7), (1, 0.20), (2, 0.45), (3, 0.35))
        elif headroom >= 3:
            probs = ((0, self.skip_prob), (1, 0.30), (2, 0.50), (3, 0.20))
        elif headroom >= 2:
            probs = ((0, self.skip_prob + 0.05), (1, 0.55), (2, 0.35), (3, 0.10))
        else:
            probs = ((0, self.skip_prob + 0.10), (1, 0.70), (2, 0.25), (3, 0.05))

        total = sum(weight for _, weight in probs)
        normalized = [(value, weight / total) for value, weight in probs]
        r = random.random()
        cumulative = 0.0
        for value, weight in normalized:
            cumulative += weight
            if r <= cumulative:
                return value
        return normalized[-1][0]

    def _toggle(self) -> None:
        self.enabled = not self.enabled
        state = "ON" if self.enabled else "OFF"
        print(
            f"[toggle] injector={state} cps={self.cps_counter.current()} "
            f"(cap={self.cps_cap}, base_delay={self.base_delay_ms:.1f}ms, jitter={self.jitter_ms:.1f}ms, "
            f"gate={self.physical_counter.current()}/{self.activation_clicks})"
        )

    def _handle_toggle_chord(self, chord_down: bool) -> None:
        now = time.monotonic()
        if chord_down and (
            not self._was_toggle_chord_down or (now - self._last_toggle_at) > self.toggle_cooldown_s
        ):
            self._toggle()
            self._last_toggle_at = now
        self._was_toggle_chord_down = chord_down

    def _mark_synthetic(self, marker: int) -> None:
        with self.synthetic_ids_lock:
            self.synthetic_ids.add(marker)

    def _consume_synthetic(self, marker: int) -> bool:
        if marker == 0:
            return False
        with self.synthetic_ids_lock:
            if marker in self.synthetic_ids:
                self.synthetic_ids.remove(marker)
                return True
        return False

    def _make_mouse_event(self, event_type: int, x: float, y: float, marker: int):
        event = CGEventCreateMouseEvent(None, event_type, (x, y), kCGMouseButtonLeft)
        CGEventSetIntegerValueField(event, kCGMouseEventClickState, 1)
        CGEventSetIntegerValueField(event, kCGEventSourceUserData, marker)
        return event

    def _post_click_quartz(self, base_x: float, base_y: float) -> None:
        marker = random.getrandbits(52)
        self._mark_synthetic(marker)

        x = base_x + random.uniform(-2.0, 2.0)
        y = base_y + random.uniform(-2.0, 2.0)

        down = self._make_mouse_event(kCGEventLeftMouseDown, x, y, marker)
        up = self._make_mouse_event(kCGEventLeftMouseUp, x, y, marker)

        CGEventPost(kCGHIDEventTap, down)
        time.sleep(0.001 + random.uniform(0.0, 0.001))
        CGEventPost(kCGHIDEventTap, up)

        self.cps_counter.add()

    def _post_click_pynput(self, base_x: float, base_y: float) -> None:
        from pynput.mouse import Button

        assert self._pynput_controller is not None
        x = base_x + random.uniform(-2.0, 2.0)
        y = base_y + random.uniform(-2.0, 2.0)
        with self._pynput_click_lock:
            self._pynput_controller.position = (int(round(x)), int(round(y)))
            self._pynput_controller.click(Button.left, 1)
        self.cps_counter.add()

    def _inject_worker(self, x: float, y: float, post_click) -> None:
        n_extra = self._weighted_extras()
        for _ in range(n_extra):
            if self.cps_counter.current() >= self.cps_cap:
                return

            delay_ms = self.base_delay_ms + random.uniform(-self.jitter_ms, self.jitter_ms)
            delay_s = max(0.0, delay_ms / 1000.0)
            time.sleep(delay_s)

            if self.cps_counter.current() >= self.cps_cap:
                return

            post_click(x, y)

    def _handle_flags_quartz(self, event) -> None:
        flags = CGEventGetFlags(event)
        chord_down = bool(flags & kCGEventFlagMaskControl) and bool(flags & kCGEventFlagMaskShift)
        self._handle_toggle_chord(chord_down)

    def _on_physical_left_down(self, x: float, y: float, post_click) -> None:
        self.cps_counter.add()
        self.physical_counter.add()
        self._update_injector_activity()
        if not self.enabled:
            return
        if not self.injector_active:
            return

        worker = threading.Thread(
            target=self._inject_worker,
            args=(x, y, post_click),
            daemon=True,
        )
        worker.start()

    def _quartz_callback(self, proxy, event_type, event, refcon, post_click):
        if event_type in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
            if self.tap is not None:
                CGEventTapEnable(self.tap, True)
            return event

        if event_type == kCGEventFlagsChanged:
            self._handle_flags_quartz(event)
            return event

        if event_type != kCGEventLeftMouseDown:
            return event

        marker = int(CGEventGetIntegerValueField(event, kCGEventSourceUserData))
        if self._consume_synthetic(marker):
            return event

        loc = CGEventGetLocation(event)
        self._on_physical_left_down(loc.x, loc.y, post_click)
        return event

    def run_macos(self) -> None:
        if not _HAS_QUARTZ:
            raise RuntimeError(
                "Quartz not available. Install with: pip install pyobjc-framework-Quartz"
            )

        post_click = self._post_click_quartz

        def callback(proxy, event_type, event, refcon):
            return self._quartz_callback(proxy, event_type, event, refcon, post_click)

        mask = (1 << kCGEventLeftMouseDown) | (1 << kCGEventFlagsChanged)
        tap = CGEventTapCreate(
            kCGSessionEventTap,
            kCGHeadInsertEventTap,
            kCGEventTapOptionDefault,
            mask,
            callback,
            None,
        )
        if tap is None:
            raise RuntimeError(
                "Failed to create event tap. Grant Accessibility permissions to your terminal/Python app."
            )
        self.tap = tap

        source = CFMachPortCreateRunLoopSource(None, tap, 0)
        CFRunLoopAddSource(CFRunLoopGetCurrent(), source, kCFRunLoopCommonModes)
        CGEventTapEnable(tap, True)

        print("Double-click injector listening (macOS / Quartz).")
        print("Press Ctrl+Shift to toggle ON/OFF.")
        print(
            f"Defaults: cap={self.cps_cap}, base_delay={self.base_delay_ms:.1f}ms, "
            f"jitter={self.jitter_ms:.1f}ms, skip_prob={self.skip_prob:.2f}, "
            f"gate={self.activation_clicks} clicks/{self.physical_counter.window_seconds:.1f}s "
            f"(off at <= {self.deactivation_clicks})"
        )
        CFRunLoopRun()

    def run_pynput(self) -> None:
        from pynput import keyboard, mouse
        from pynput.keyboard import Key
        from pynput.mouse import Controller

        self._pynput_controller = Controller()
        post_click = self._post_click_pynput
        ctrl_keys = (Key.ctrl, Key.ctrl_l, Key.ctrl_r)
        shift_keys = (Key.shift, Key.shift_l, Key.shift_r)

        def set_mod(key, down: bool) -> None:
            if key in ctrl_keys:
                with self._pynput_mod_lock:
                    self._pynput_ctrl_down = down
                    chord = self._pynput_ctrl_down and self._pynput_shift_down
                self._handle_toggle_chord(chord)
            elif key in shift_keys:
                with self._pynput_mod_lock:
                    self._pynput_shift_down = down
                    chord = self._pynput_ctrl_down and self._pynput_shift_down
                self._handle_toggle_chord(chord)

        def on_press(key) -> None:
            try:
                set_mod(key, True)
            except AttributeError:
                pass

        def on_release(key) -> None:
            try:
                set_mod(key, False)
            except AttributeError:
                pass

        def on_click(x, y, button, pressed) -> None:
            if not pressed or button != mouse.Button.left:
                return
            self._on_physical_left_down(float(x), float(y), post_click)

        self._pynput_mouse = mouse.Listener(on_click=on_click)
        self._pynput_keyboard = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._pynput_mouse.start()
        self._pynput_keyboard.start()

        print("Double-click injector listening (pynput: Windows / Linux).")
        print("Press Ctrl+Shift to toggle ON/OFF.")
        print(
            f"Defaults: cap={self.cps_cap}, base_delay={self.base_delay_ms:.1f}ms, "
            f"jitter={self.jitter_ms:.1f}ms, skip_prob={self.skip_prob:.2f}, "
            f"gate={self.activation_clicks} clicks/{self.physical_counter.window_seconds:.1f}s "
            f"(off at <= {self.deactivation_clicks})"
        )
        print("Note: On Linux X11, you may need permission to read input devices; Wayland support varies.")

        self._pynput_mouse.join()

    def run(self) -> None:
        if sys.platform == "darwin":
            self.run_macos()
        else:
            self.run_pynput()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cross-platform click injector with CPS governor (macOS: Quartz; Windows/Linux: pynput)."
    )
    parser.add_argument("--cps-cap", type=int, default=24, help="Maximum rolling CPS cap.")
    parser.add_argument(
        "--base-delay",
        type=float,
        default=25.0,
        help="Base delay in milliseconds before injected clicks.",
    )
    parser.add_argument(
        "--jitter",
        type=float,
        default=12.0,
        help="Random +/- jitter in milliseconds applied to each injected delay.",
    )
    parser.add_argument(
        "--skip-prob",
        type=float,
        default=0.10,
        help="Chance to inject 0 extra clicks for a physical click.",
    )
    parser.add_argument(
        "--activation-window",
        type=float,
        default=1.3,
        help="Physical-click window (seconds) for gate activation.",
    )
    parser.add_argument(
        "--activation-clicks",
        type=int,
        default=5,
        help="Minimum physical clicks inside activation window to enable injector activity.",
    )
    parser.add_argument(
        "--deactivation-clicks",
        type=int,
        default=2,
        help="If physical clicks in window drop to this threshold, pause injector activity.",
    )
    parser.add_argument(
        "--toggle-cooldown-ms",
        type=float,
        default=120.0,
        help="Ctrl+Shift toggle debounce in milliseconds.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    injector = DoubleClickInjector(
        cps_cap=max(1, args.cps_cap),
        base_delay_ms=max(0.0, args.base_delay),
        jitter_ms=max(0.0, args.jitter),
        skip_prob=args.skip_prob,
        activation_window_s=max(0.4, args.activation_window),
        activation_clicks=max(2, args.activation_clicks),
        deactivation_clicks=max(1, args.deactivation_clicks),
        toggle_cooldown_s=max(0.05, args.toggle_cooldown_ms / 1000.0),
    )
    if sys.platform == "darwin" and not _HAS_QUARTZ:
        print("Error: On macOS, install pyobjc-framework-Quartz: pip install pyobjc-framework-Quartz", file=sys.stderr)
        sys.exit(1)
    if sys.platform != "darwin":
        try:
            import pynput  # noqa: F401
        except ImportError:
            print("Error: Install pynput: pip install pynput", file=sys.stderr)
            sys.exit(1)
    injector.run()


if __name__ == "__main__":
    main()
