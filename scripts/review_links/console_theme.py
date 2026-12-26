"""The color tokens, base type and page list width of the console pages, in the light, dark and High contrast themes.

page_frame owns the main column and the page title; this module holds no main or h1 rule.
"""
from __future__ import annotations

# A page takes the tokens alone, or the tokens and the base rules.
TOKENS_PLACEHOLDER = "/*__CONSOLE_TOKENS__*/"
PLACEHOLDER = "/*__CONSOLE_THEME__*/"

# The console page list and the Alerts section list use this width.
PAGE_LIST_WIDTH = "244px"

_LIGHT_QUOTA = "--error:#c22d2c;--warning:#8a5a00"
_DARK_QUOTA = "--error:#ef7372;--warning:#e3a83f"
_CONTRAST_QUOTA = "--error:#ffffff;--warning:#d6d6d6"

_LIGHT = ("--bg:#f6f5f2;--card:#fcfcfb;--line:#dcdad4;--hover:#efede8;--ink:#0b0b0b;--ink-2:#52514e;--ink-3:#66645f;"
          "--filter-selected-bg:#19467f;--filter-selected-ink:#fcfcfb;"
          "--filled-accent:#2a76d6;--filled-accent-ink:#fff;"
          f"--accent:#2a78d6;--room:#1baf7a;{_LIGHT_QUOTA};--edge:rgb(0 0 0 / 0.18)")
_DARK = ("--bg:#121211;--card:#1a1a19;--line:#34332f;--hover:#242422;--ink:#f0efec;--ink-2:#c3c2b7;--ink-3:#9a988f;"
         "--filter-selected-bg:#24599a;--filter-selected-ink:#f0efec;"
         "--filled-accent:var(--accent);--filled-accent-ink:#fff;"
         f"--accent:#3987e5;--room:#199e70;{_DARK_QUOTA};--edge:rgb(0 0 0 / 0.6)")
_CONTRAST = ("--bg:#000000;--card:#101010;--line:#7c7c7c;--hover:#1c1c1c;--ink:#ffffff;--ink-2:#dedede;--ink-3:#bdbdbd;"
             "--filter-selected-bg:var(--accent);--filter-selected-ink:var(--bg);"
             "--filled-accent:var(--accent);--filled-accent-ink:var(--bg);"
             f"--accent:#8cd2ff;--room:#eeeeee;{_CONTRAST_QUOTA};--edge:#7c7c7c")

_HC = ':root[data-theme="contrast"]'
# The High contrast theme marks links, controls and focus more strongly than the token values alone can.
_CONTRAST_RULES = f"""{_HC} a{{color:var(--accent);text-decoration:underline}}
{_HC} :is(input,textarea)::placeholder{{color:var(--ink-3);opacity:1}}
{_HC} :is(button,input,select,textarea){{accent-color:var(--accent)}}
{_HC} :is(input:not([type=hidden]),textarea,select){{border-color:var(--ink-3)}}
{_HC} button{{color:var(--ink)}}
{_HC} :is(button,summary):is(:hover,:active){{box-shadow:none}}
{_HC} :is(button,summary):is(:hover,:active):not([aria-pressed=true],:disabled,[aria-disabled=true]){{text-decoration:underline}}
{_HC} button:disabled{{color:var(--ink-3);opacity:1}}
{_HC} [data-schedule-picker] [aria-selected=true]{{background:var(--accent);color:var(--bg)}}
{_HC} :is(.list-tell [value="tell"]:enabled,[data-feedback-form] button[data-suggested],
.schedule-dialog :is(.primary,[aria-pressed=true]),
[data-later-menu] .primary,[data-later-menu] [aria-selected=true],[data-later-menu] [role=option]:hover,
[data-later-menu] [role=menuitem]:focus){{color:var(--bg)}}
{_HC} [data-filter-row] button{{border-color:var(--ink-3)}}
{_HC} [data-filter-row] button[data-filter-count="0"][aria-pressed=false]{{color:var(--ink-3);opacity:1}}
{_HC} [data-filter-row] button[aria-pressed=true]{{color:var(--bg);border-color:var(--accent)}}
{_HC} .studio-tabs [data-filter-row] button[aria-pressed=true]{{background:var(--card);color:var(--ink)}}
{_HC} .studio-tabs [data-filter-row] button:hover{{background:var(--hover)}}
{_HC} .studio-tabs [data-filter-row] button::after{{background:var(--card);height:24px}}
{_HC} .studio-initial{{background:var(--hover);color:var(--ink)}}
{_HC} .studio-tabs button[aria-pressed=true] .studio-initial{{background:var(--accent);color:var(--bg)}}
{_HC} .staff-name{{color:inherit !important}}
{_HC} .list-table th[data-list-producer] button{{color:inherit}}
{_HC} .list-toggle{{color:var(--ink-2)}}
{_HC} .list-top-band{{background:var(--card);border-color:var(--line)}}
{_HC} .list-state.scheduled{{color:var(--ink-2);background:var(--hover)}}
{_HC} .list-log>li.question{{--type-color:var(--line)}}
{_HC} .list-ask button:enabled{{color:var(--bg)}}
{_HC} :is([data-feedback-form],[data-review-form],.list-ask) button:disabled:not([role=menu] *,.schedule-dialog *,[data-copy-code]){{
 color:var(--ink-3);opacity:1;background:var(--card);border-color:var(--ink-3)
}}
{_HC} .list-ask button:disabled{{border-width:1px;border-style:solid}}
{_HC} :is(:focus-visible,textarea:focus){{outline:2px solid var(--accent);outline-offset:3px}}
{_HC} .list-row[data-record-highlight]{{background:var(--hover)}}
@media (prefers-reduced-motion:reduce){{{_HC} *,{_HC} *::before,{_HC} *::after{{animation-duration:0s !important;transition-duration:0s !important}}}}
"""


def palette(light: str, dark: str, contrast: str, *, scheme: bool = False, scope: str = "") -> str:
    """Give the light, dark and High contrast values for the saved theme, or for the system mode when none is saved.

    `scope` names elements below the root that take the values, for example `" .workspace"`.
    """
    light_scheme = "color-scheme:light;" if scheme else ""
    dark_scheme = "color-scheme:dark;" if scheme else ""
    return (f":root{scope}{{{light_scheme}{light}}}\n"
            + f'@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){scope}{{{dark_scheme}{dark}}}}}\n'
            + f':root[data-theme="dark"]{scope}{{{dark_scheme}{dark}}}\n'
            + f':root[data-theme="contrast"]{scope}{{{dark_scheme}{contrast}}}\n')


def scoped_tokens(scope: str) -> str:
    """Give the console colors to the elements that `scope` names, below the root."""
    return palette(_LIGHT, _DARK, _CONTRAST, scheme=True, scope=scope)


# Scale lightness and chroma together to keep the hue in the sRGB gamut.
_STAFF_INK = """
[style*="--producer-label-color"] th[data-list-producer] button,
[style*="--producer-label-color"] .list-row td[data-label="Producer"]::before,
.staff-name,:is(.org-name,.org-by,.org-queue-head>b,select[name=assignee] option,option[data-showrunner])[style]{
 --staff-source:var(--staff-color,currentColor);
 --staff-ink:light-dark(oklch(from var(--staff-source) min(l,0.44) calc(c * 0.44 / max(l,0.44)) h),var(--staff-source));
 -webkit-text-fill-color:var(--staff-ink)}
option[data-showrunner][style]{color:var(--staff-ink)}
th[data-list-producer] [data-sort-mark],
.record-filter-row button[aria-pressed=true] .staff-name{-webkit-text-fill-color:currentColor}
"""

TOKENS = scoped_tokens("") + _CONTRAST_RULES + _STAFF_INK
QUOTA_TOKENS = palette(_LIGHT_QUOTA, _DARK_QUOTA, _CONTRAST_QUOTA)
TOOLTIP_STYLE = palette("--tooltip-bg:#192339;--tooltip-ink:#fff",
                        "--tooltip-bg:#e4eaf4;--tooltip-ink:#10151e",
                        "--tooltip-bg:#fff;--tooltip-ink:#000") + (
    ".tooltip{padding:7px 11px;background:var(--tooltip-bg);color:var(--tooltip-ink);border-radius:6px;"
    "font-size:12px;font-weight:500;box-shadow:0 3px 12px #0002;z-index:5}\n"
)
CSS = TOKENS + (
       "*{box-sizing:border-box}\n"
       'body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}\n'
       "h2{font-size:1.05rem;margin:0 0 4px}\n"
       ".card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 18px 14px;margin:0 0 16px}\n"
       ".note{color:var(--ink-2);font-size:0.86rem;margin:6px 0 0;max-width:78ch}\n"
       # A wide table scrolls inside its card, and a shadow marks more columns at the right edge.
       ".scroll{overflow-x:auto;background:linear-gradient(to left,var(--card) 40%,transparent) right/36px 100% no-repeat local,"
       "radial-gradient(farthest-side at 100% 50%,var(--edge),transparent) right/14px 100% no-repeat scroll}\n")


def with_theme(source: str) -> str:
    """Put the theme, or only its tokens, where the page source holds a placeholder."""
    if source.count(PLACEHOLDER) + source.count(TOKENS_PLACEHOLDER) != 1:
        raise ValueError(f"the page source needs one {PLACEHOLDER} or one {TOKENS_PLACEHOLDER}")
    return source.replace(PLACEHOLDER, CSS).replace(TOKENS_PLACEHOLDER, TOKENS)
