"""Line icons for the pages (inline SVG, drawn in the text colour). Used instead of emoji, which look different on
every computer and phone. In a template: {{ icon("alert") }} or {{ icon("check", 14) }}."""
from __future__ import annotations

from markupsafe import Markup

PATHS = {
    "dashboard": '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/>'
                 '<rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
    "list": '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
    "import": '<path d="M12 3v12M7 10l5 5 5-5M4 21h16"/>',
    "file": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/>',
    "history": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M2 12h3M19 12h3'
                'M4.9 19.1L7 17M17 7l2.1-2.1"/>',
    "start": '<path d="M5 3v18"/><path d="M5 4h12l-2.5 4L17 12H5"/>',
    "eye": '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    "lock": '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    "alert": '<circle cx="12" cy="12" r="9"/><path d="M12 8v5M12 16h.01"/>',
    "error": '<circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/>',
    "check": '<path d="M5 12l5 5 9-10"/>',
    "tip": '<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10.5c.7.7 1 1.5 1 2.5h6c0-1 .3-1.8 1-2.5A6 6 0 0 0 12 3z"/>',
    "chat": '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/>',
    "coffee": '<path d="M4 8h13v6a5 5 0 0 1-5 5H9a5 5 0 0 1-5-5zM17 10h1.5a2.5 2.5 0 0 1 0 5H17M8 2v3M12 2v3"/>',
    "sparkle": '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8zM19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2'
               'L16 19l2.2-.8z"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
    "download": '<path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "save": '<path d="M5 3h11l3 3v13a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2z"/><path d="M8 3v5h7V3M8 21v-7h8v7"/>',
    "trend": '<path d="M3 17l6-6 4 4 8-8M15 7h6v6"/>',
    # event types
    "vest": '<path d="M12 3l2.5 5 5.5.8-4 3.9.9 5.5L12 15.6 7.1 18.2 8 12.7 4 8.8l5.5-.8z"/>',
    "sale": '<path d="M7 17L17 7M9 7h8v8"/>',
    "buy": '<path d="M17 7L7 17M15 17H7V9"/>',
    "dividend": '<circle cx="12" cy="12" r="9"/><path d="M14.5 9.5c-.4-.9-1.3-1.5-2.5-1.5-1.5 0-2.5.8-2.5 2 0 2.8 5 1.4 5 4.1 0 1.2-1 '
                '1.9-2.5 1.9-1.3 0-2.2-.6-2.6-1.6M12 6v2M12 16v2"/>',
    "drip": '<path d="M3 12a9 9 0 0 1 15.5-6.2L21 8M21 3v5h-5M21 12a9 9 0 0 1-15.5 6.2L3 16M3 21v-5h5"/>',
    "split": '<path d="M12 21v-8M12 13L6 4M12 13l6-9M3 7l3-3 3 3M15 7l3-3 3 3"/>',
    "transfer": '<path d="M4 8h14l-3-3M20 16H6l3 3"/>',
    "opening": '<path d="M5 21V4M5 4h11l-2 4 2 4H5"/>',
    "roc": '<path d="M9 14L4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/>',
}


def icon(name: str, size: int = 16, label: str = "") -> Markup:
    """An inline SVG icon. With a label it is announced to screen readers; otherwise it is decoration."""
    a11y = f'role="img" aria-label="{Markup.escape(label)}"' if label else 'aria-hidden="true"'
    return Markup(f'<svg class="icon" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                  f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" {a11y}>{PATHS[name]}</svg>')


EVENT_ICONS = {"vest": "vest", "espp": "plus", "sale": "sale", "buy": "buy", "dividend": "dividend", "tax": "dividend", "drip": "drip",
               "split": "split", "transfer": "transfer", "opening": "opening", "roc": "roc"}


def sparkline(values, width: int = 120, height: int = 28, label: str = "") -> Markup:
    """A tiny step line of a series (e.g. ACB per share after each event), for a table cell."""
    vals = [float(v) for v in values if v is not None]
    if len(vals) < 2:
        return Markup("")
    lo, hi = min(vals), max(vals)
    step = width / (len(vals) - 1)
    ys = ([height / 2] * len(vals) if hi == lo                      # unchanged: a level line in the middle
          else [height - 3 - (v - lo) / (hi - lo) * (height - 6) for v in vals])
    d = f"M0 {ys[0]:.1f}" + "".join(f"H{i * step:.1f}V{y:.1f}" for i, y in enumerate(ys[1:], 1))
    a11y = f'role="img" aria-label="{Markup.escape(label)}"' if label else 'aria-hidden="true"'
    return Markup(f'<svg class="spark" width="{width}" height="{height}" viewBox="0 0 {width} {height}" fill="none" '
                  f'stroke="currentColor" stroke-width="1.8" {a11y}><path d="{d}"/></svg>')
