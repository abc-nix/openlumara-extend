"""abc-extras — the chat header, re-added without patching core.

Core stopped including templates/chat/header.html, but it still calls
{{ extension_slot("below_header") }} as the first thing inside #chat-window —
the spot the include used to occupy. This module hosts the header shell there
(webui/templates/chat/index.html) and keeps the header's own extension slots
alive, so the other modules' header buttons render again too.

What this module ships:
  webui/templates/chat/index.html   -> macro below_header(): the <header> shell
      * the sidebar toggle (nowhere else in the UI has one)
      * the live chat name
      * {{ extension_slot("left"/"right", "chat/header.html") }}
  webui/templates/chat/header.html  -> macro right()/left():
      * the stream-state bubble (idle / thinking / calling tools / ...)
      * the model dropdown
      * the settings gear
  webui/assets/css/chat_header.css  -> vendored copy of the shell's styling and
                                       frosted pass, used only when the core
                                       rules are gone (zero-specificity scoping)
  webui/assets/css/abc_extras.css   -> dot, tones and the lighter bubble styles
  webui/assets/js/abc_extras.js     -> short labels for the backend's stream states
  webui/assets/js/chat_header.js    -> feeds the shell's height into
                                       --header-height (core's init.js does the
                                       same while it exists)

Nothing in core is edited, and the module ships no AI tools: it is pure WebUI.

The shell keeps the <header> tag, so the core layout keeps treating it as the
chat header: #messages runs under it, third-party rules like
`#chat-window > header` match, and core's init.js tracks its height for free.
Show/hide is server-side, so it takes effect on the next page load after
saving settings — same as this module's other toggles.

The dropdown reuses core's modelQuickSwitch() component (assets/js/components/
model_switcher.js, loaded on every page), so it stays in sync with the settings
modal and the input bar exactly like the built-in one did. That also means two
dropdowns appear if the built-in switcher is still on: turn off
channels.webui.enable_model_switcher when this module shows its own.
"""

import core


class AbcExtras(core.module.Module):
    """Re-adds the chat header and the elements the core layout no longer renders."""

    category = "utilities"

    settings = {
        "enable_webui_extension": {
            "default": True,
            "description": "Load this module's header shell, slot, styles and scripts.",
        },
        "show_chat_header": {
            "type": "boolean",
            "default": True,
            "description": "Render the chat header: sidebar toggle, title, and the module slots for the buttons below. Turn it off to hide the whole bar (e.g. if upstream ever ships its own header again).",
        },
        "header_title": {
            "type": "select",
            "default": "app",
            "depends": {"show_chat_header": True},
            "description": "What the header shows in the middle. 'App name' matches the removed core header; 'Chat name' follows the open chat (auto-generated titles are long, so it truncates); 'Nothing' leaves only the controls.",
            "options": {
                "app": "App name",
                "chat": "Chat name (truncates)",
                "none": "Nothing",
            },
        },
        "header_title_text": {
            "type": "text",
            "default": "OpenLumara",
            "depends": {"show_chat_header": True, "header_title": "app"},
            "description": "Text shown when the header title is set to 'App name'.",
        },
        "show_model_switcher": {
            "type": "boolean",
            "default": True,
            "depends": {"show_chat_header": True},
            "description": "Show the model dropdown in the chat header. Turn off the built-in one (Settings -> WebUI -> 'enable_model_switcher') or you get a second copy in the input bar.",
        },
        "show_settings_button": {
            "type": "boolean",
            "default": True,
            "depends": {"show_chat_header": True},
            "description": "Show a settings gear in the header, replacing the one the core moved to the sidebar footer. Hidden automatically when admin settings are disabled (window.ADMIN_SETTINGS_DISABLED), exactly like the core button was.",
        },
        "show_stream_state": {
            "type": "boolean",
            "default": True,
            "depends": {"show_chat_header": True},
            "description": "Show the stream-state bubble in the chat header: idle, thinking, streaming, calling tools, and so on.",
        },
        "state_style": {
            "type": "select",
            "default": "badge",
            "depends": {"show_chat_header": True, "show_stream_state": True},
            "description": "How the state bubble looks.",
            "options": {
                "badge": "Bordered pill (the old core look)",
                "text": "Plain text, no border",
                "dot": "Only a coloured dot; the full state shows on hover",
            },
        },
        "hide_state_when_idle": {
            "type": "boolean",
            "default": False,
            "depends": {"show_chat_header": True, "show_stream_state": True},
            "description": "Hide the bubble while nothing is happening, so only actual activity shows it.",
        },
        "header_slot": {
            "type": "select",
            "default": "right",
            "depends": {"show_chat_header": True},
            "description": "Which region of the header renders these elements: 'right' sits with the controls, 'center' is the strip just before that cluster, 'left' sits next to the title. A module always renders *inside* the slot that calls it, so 'before/after the slot' is not expressible here -- and across modules the order inside one slot is alphabetical by module name.",
            "options": {
                "right": "Right side, with the header controls",
                "center": "Center strip, just before the right cluster",
                "left": "Left side, next to the title",
            },
        },
        "cluster_order": {
            "type": "number",
            "default": 0,
            "min": -999,
            "max": 999,
            "depends": {"show_chat_header": True},
            "description": "Position inside the header cluster, as a CSS flex order. The cluster is a flex row, so this is the same trick chat-pro uses (it pins itself at order 99 to land after the other buttons). -1 renders before libreta and other default (0) modules; 0 keeps the alphabetical default; 100+ renders after chat-pro.",
        },
        "element_order": {
            "type": "select",
            "default": "state_first",
            "depends": {"show_chat_header": True},
            "description": "Which element comes first when both are shown.",
            "options": {
                "state_first": "State bubble, then model dropdown",
                "model_first": "Model dropdown, then state bubble",
            },
        },
    }
