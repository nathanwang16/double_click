# double_click
DC for bedwars — **macOS**, **Windows**, and **Linux** (see platform notes below).


## functions

The program runs in the foreground and listens for **left mouse button presses**. It does not modify game files; it only synthesizes extra mouse clicks according to the rules below.

### Rolling CPS counter
- Maintains how many clicks (physical + injected) occurred in the **last 1 second**.
- Injected bursts are **blocked** when this rolling count would exceed `--cps-cap`, so sustained CPS stays bounded and less mechanically flat.

### Physical “gate” (activation window)
- Counts **physical** left clicks in a sliding window (`--activation-window` seconds).
- When physical clicks in that window reach **`--activation-clicks`**, the injector considers the session “active” and may add extra clicks (only while the feature is toggled **ON**).
- When physical clicks in the window fall to **`--deactivation-clicks`** or below, injection activity pauses until you click fast enough again.
- This avoids injecting when you are not actually clicking rapidly (e.g. menus, walking).

### Weighted extra clicks per physical click
- Each time you press the left button (and the gate + toggle allow it), a **random number of extra click pairs** (down+up) is scheduled on a **background thread** so the listener returns immediately (avoids macOS event-tap timeouts).
- How many extras depends on **headroom** under the CPS cap and on **`--skip-prob`**: more headroom tends toward more extras; higher skip probability increases the chance of **zero** extras for that physical press.
- Delays between injected clicks are **`--base-delay`** milliseconds plus random **`--jitter`** (±ms), clamped so delays are not negative.

### Injected click shape (anti-pattern noise)
- Injected clicks use **click state 1** (macOS Quartz path) so the OS does not merge them into double-click gestures.
- Click position is jittered by a **small random offset** (about ±2 pixels) around your press so successive events are not identical coordinates.
- On **Windows/Linux** (`pynput`), the mouse cursor is moved to the jittered point for each synthetic click (how games interpret this depends on the title).

### Toggle
- **Ctrl+Shift** toggles the injector **ON/OFF** (debounced by **`--toggle-cooldown-ms`**).
- Each toggle prints a short status line with approximate CPS and current limits.

### Platform backends
| OS | Mechanism | Notes |
|----|-----------|--------|
| **macOS** | `CGEventTap` (Quartz) | Requires **Accessibility** for Terminal/your Python host. Uses tagged synthetic events so the tap ignores its own injections. |
| **Windows** | `pynput` | Typically works without extra setup; some games with aggressive anti-cheat may block synthetic input. |
| **Linux** | `pynput` | **X11** is the well-supported case. **Wayland** often restricts global input capture; behavior may be limited or require compositor-specific setup. You may need permission to read input devices (`input` group, etc.). |

### Command-line entry
- Run: `python3 double_click.py` with optional arguments below. **Ctrl+C** stops the program.


## User-controllable parameters (CLI)

All arguments are optional; defaults are chosen for PvP-style clicking.

| Argument | Default | Meaning |
|----------|---------|---------|
| `--cps-cap` | `24` | Maximum clicks per second in a **1s rolling** window (physical + injected combined). |
| `--base-delay` | `25` | Base delay in **milliseconds** before each **injected** click in a burst. |
| `--jitter` | `12` | Random **±milliseconds** added to each injected delay (human-like variance). |
| `--skip-prob` | `0.10` | Baseline probability weight toward injecting **no** extra clicks for a given physical press (clamped internally with other weights). |
| `--activation-window` | `1.3` | Length of the sliding window (**seconds**) used for the physical click gate. |
| `--activation-clicks` | `5` | Minimum **physical** left clicks in that window to arm injection (minimum enforced: 2). |
| `--deactivation-clicks` | `2` | If physical clicks in the window drop to this count or below, disarm injection (must be less than activation clicks). |
| `--toggle-cooldown-ms` | `120` | Minimum time between **Ctrl+Shift** toggles to avoid chatter (milliseconds). |

**Example:**
```bash
python3 double_click.py --cps-cap 22 --base-delay 28 --jitter 14 --skip-prob 0.12
```


## Dependencies

- **macOS:** `pyobjc-framework-Quartz` — `pip install pyobjc-framework-Quartz`
- **Windows / Linux:** `pynput` — `pip install pynput`

You only need the package for the OS you run on; the script selects the backend automatically.


## Setup

- **macOS:** Grant **Accessibility** to the app running Python (Terminal, iTerm, VS Code integrated terminal, etc.).
- **Windows / Linux:** Install `pynput`. On Linux, prefer **X11** for global listeners; ensure your user can access input devices if you get permission errors.


## Design notes (original plan summary)

### Mechanism (macOS)
**CGEventTap** on `kCGSessionEventTap`, intercepting `kCGEventLeftMouseDown` and modifier changes. Callback returns immediately — injection runs on a daemon thread to avoid tap timeout auto-disable.

### Anti-cheat-oriented noise (conceptual)
The design targets **less mechanical** timing: weighted extras, jittered delays, occasional skips, and a CPS ceiling.

### Core flow (logical)
```
physical left-down arrives
  → listener returns quickly
  → daemon thread:
      rolling CPS check
      n_extra = weighted random (depends on cap headroom + skip_prob)
      for each extra:
           if at cap: stop
           sleep(base_delay ± jitter)
           post synthetic click
           increment rolling CPS
```
