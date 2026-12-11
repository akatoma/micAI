"""Visual theme aligned with the Digital Agency Design System (DADS).

Token values follow the public primitive palette used by
https://design.digital.go.jp/dads/ (blue-900 key color, Noto Sans JP,
16px body text, 8px radius, black + yellow focus ring).
The component styles live in style.css.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import gradio as gr
from gradio.themes.utils import colors, fonts, sizes

# Primitive blue (50–1200 compressed into Gradio's 10 steps).
_BLUE = colors.Color(
    name="dads_blue",
    c50="#e8f1fe",
    c100="#d9e6ff",
    c200="#c5d7fb",
    c300="#9db7f9",
    c400="#7096f8",
    c500="#4979f5",
    c600="#0031d8",
    c700="#0017c1",
    c800="#00118f",
    c900="#000071",
    c950="#000060",
)

# Solid gray. 800 is body text (#333). 536 is the AA subdued text (#767676).
_GRAY = colors.Color(
    name="dads_gray",
    c50="#f2f2f2",
    c100="#e6e6e6",
    c200="#cccccc",
    c300="#b3b3b3",
    c400="#949494",
    c500="#767676",
    c600="#666666",
    c700="#4d4d4d",
    c800="#333333",
    c900="#1a1a1a",
    c950="#1a1a1a",
)

_TEXT = sizes.Size(
    name="text_dads",
    xxs="14px",
    xs="14px",
    sm="14px",
    md="16px",
    lg="16px",
    xl="20px",
    xxl="32px",
)

_SPACE = sizes.Size(
    name="spacing_dads",
    xxs="4px",
    xs="8px",
    sm="8px",
    md="16px",
    lg="24px",
    xl="24px",
    xxl="40px",
)

_RADIUS = sizes.Size(
    name="radius_dads",
    xxs="4px",
    xs="4px",
    sm="8px",
    md="8px",
    lg="8px",
    xl="12px",
    xxl="16px",
)

BLUE_200 = "#c5d7fb"
BLUE_900 = "#0017c1"
BLUE_1000 = "#00118f"
ERROR_1 = "#ec0000"
ERROR_2 = "#ce0000"
GRAY_50 = "#f2f2f2"
GRAY_420 = "#949494"
GRAY_536 = "#767676"
GRAY_600 = "#666666"
GRAY_800 = "#333333"
GRAY_900 = "#1a1a1a"
WHITE = "#ffffff"
LINK_VISITED = "#6c006c"
LINK_ACTIVE = "#8b3200"

CSS = Path(__file__).with_name("style.css").read_text(encoding="utf-8")


def build_theme() -> gr.themes.Base:
    theme = gr.themes.Base(
        primary_hue=_BLUE,
        secondary_hue=_BLUE,
        neutral_hue=_GRAY,
        text_size=_TEXT,
        spacing_size=_SPACE,
        radius_size=_RADIUS,
        font=(
            fonts.GoogleFont("Noto Sans JP", weights=(400, 700)),
            "-apple-system",
            "BlinkMacSystemFont",
            "sans-serif",
        ),
        font_mono=(
            fonts.GoogleFont("Noto Sans Mono", weights=(400, 700)),
            "monospace",
        ),
    )
    # Light only: every *_dark token mirrors its light value.
    tokens = dict(
        body_background_fill=WHITE,
        body_text_color=GRAY_800,
        body_text_size="16px",
        body_text_weight="400",
        body_text_color_subdued=GRAY_536,
        background_fill_primary=WHITE,
        background_fill_secondary=GRAY_50,
        border_color_accent=BLUE_900,
        border_color_primary=GRAY_420,
        color_accent=BLUE_900,
        color_accent_soft=BLUE_200,
        link_text_color=BLUE_1000,
        link_text_color_hover=BLUE_1000,
        link_text_color_active=LINK_ACTIVE,
        link_text_color_visited=LINK_VISITED,
        shadow_spread="0px",
        block_background_fill=WHITE,
        block_border_color=GRAY_420,
        block_label_background_fill="transparent",
        block_label_text_color=GRAY_900,
        block_title_background_fill="transparent",
        block_title_text_color=GRAY_900,
        block_info_text_color=GRAY_536,
        input_background_fill=WHITE,
        input_border_color=GRAY_600,
        input_placeholder_color=GRAY_536,
        button_primary_background_fill=BLUE_900,
        button_primary_background_fill_hover=BLUE_1000,
        button_primary_border_color=BLUE_900,
        button_primary_border_color_hover=BLUE_1000,
        button_primary_text_color=WHITE,
        button_primary_text_color_hover=WHITE,
        button_secondary_background_fill=WHITE,
        button_secondary_background_fill_hover=WHITE,
        button_secondary_border_color=BLUE_900,
        button_secondary_border_color_hover=BLUE_1000,
        button_secondary_text_color=BLUE_900,
        button_secondary_text_color_hover=BLUE_1000,
        button_cancel_background_fill=ERROR_2,
        button_cancel_background_fill_hover="#a90000",
        button_cancel_border_color=ERROR_2,
        button_cancel_border_color_hover="#a90000",
        button_cancel_text_color=WHITE,
        button_cancel_text_color_hover=WHITE,
        checkbox_label_background_fill=WHITE,
        checkbox_label_background_fill_hover=WHITE,
        checkbox_label_background_fill_selected=WHITE,
        checkbox_label_border_color=GRAY_420,
        checkbox_label_border_color_hover=GRAY_600,
        checkbox_label_border_color_selected=BLUE_900,
        checkbox_label_text_color=GRAY_800,
        checkbox_label_text_color_selected=GRAY_900,
        checkbox_border_color=GRAY_600,
        checkbox_border_color_focus=BLUE_900,
        checkbox_border_color_selected=BLUE_900,
        checkbox_background_color=WHITE,
        checkbox_background_color_selected=BLUE_900,
        error_background_fill="#fdeeee",
        error_border_color=ERROR_1,
        error_text_color=ERROR_2,
        error_icon_color=ERROR_1,
        panel_background_fill=WHITE,
        panel_border_color=GRAY_420,
        loader_color=BLUE_900,
    )
    # Gradio の版によって set() が受け付けるトークンが違うので、存在する引数だけ渡す
    raw = {
        **tokens,
        **{f"{k}_dark": v for k, v in tokens.items()},
        "shadow_drop": "none",
        "shadow_drop_lg": "none",
        "block_border_width": "0px",
        "block_label_border_width": "0px",
        "block_label_text_size": "16px",
        "block_label_text_weight": "700",
        "block_label_padding": "0px",
        "block_label_margin": "0px",
        "block_label_radius": "0px",
        "block_title_text_weight": "700",
        "block_title_padding": "0px",
        "block_title_radius": "0px",
        "block_padding": "0px",
        "block_radius": "8px",
        "block_shadow": "none",
        "block_info_text_size": "14px",
        "input_background_fill_focus": WHITE,
        "input_background_fill_hover": WHITE,
        "input_border_color_focus": BLUE_900,
        "input_border_color_hover": GRAY_900,
        "input_border_width": "1px",
        "input_padding": "12px 16px",
        "input_radius": "8px",
        "input_shadow": "none",
        "input_shadow_focus": "none",
        "input_text_size": "16px",
        "input_text_weight": "400",
        "button_border_width": "1px",
        "button_transition": "none",
        "button_large_padding": "12px 24px",
        "button_large_radius": "8px",
        "button_large_text_size": "16px",
        "button_large_text_weight": "700",
        "button_medium_padding": "8px 16px",
        "button_medium_radius": "8px",
        "button_medium_text_size": "16px",
        "button_medium_text_weight": "700",
        "button_small_padding": "4px 12px",
        "button_small_radius": "6px",
        "button_small_text_size": "14px",
        "button_small_text_weight": "700",
        "button_primary_shadow": "none",
        "button_primary_shadow_hover": "none",
        "button_primary_shadow_active": "none",
        "button_secondary_shadow": "none",
        "button_secondary_shadow_hover": "none",
        "button_secondary_shadow_active": "none",
        "button_cancel_shadow": "none",
        "button_cancel_shadow_hover": "none",
        "button_cancel_shadow_active": "none",
        "checkbox_label_border_width": "1px",
        "checkbox_label_text_size": "16px",
        "checkbox_label_text_weight": "400",
        "checkbox_label_shadow": "none",
        "checkbox_label_padding": "12px 16px",
        "checkbox_label_gap": "12px",
        "checkbox_border_width": "1px",
        "checkbox_border_radius": "50%",
        "prose_text_size": "16px",
        "prose_text_weight": "400",
        "prose_header_text_weight": "700",
        "section_header_text_size": "16px",
        "section_header_text_weight": "700",
        "layout_gap": "16px",
        "panel_border_width": "1px",
    }
    settable = inspect.signature(theme.set).parameters
    theme.set(**{k: v for k, v in raw.items() if k in settable})
    return theme
