# abc-extras — the chat header, re-added through module extension slots

A user module for [OpenLumara](https://github.com/Rose22/openlumara). Core stopped rendering
its own chat header, so this module hosts the bar again without touching core, and puts the
elements that used to live in it back:

- **the header itself** — the sidebar toggle (nowhere else in the UI has one), the live chat
  name, and the `left()` / `center()` / `right()` extension slots. Because it calls those slots, the header
  buttons of `delegate`, `libreta`, `project-board`, `testbench` and `windows` render again too.
- **stream-state bubble** — shows the websocket's stream state: `idle`, `sending`,
  `received`, `thinking`, `streaming`, `processing`, `preparing tools`, `calling tools`.
  Active states pulse; unknown states fall back to their raw name.
- **model dropdown** — the quick model switcher, back in the chat header.
- **settings gear** — the settings modal button, back in the header instead of the sidebar footer.

All of it is gated from **Settings → Modules → abc-extras**.

## Settings

| Setting | What it does |
|---|---|
| `enable_webui_extension` | Load this module's header shell, slot, styles and scripts at all |
| `show_chat_header` | Render the bar. Off = no header, no sidebar toggle, and no slot for the buttons below (takes effect on the next page load) |
| `show_model_switcher` | Model dropdown in the header |
| `show_stream_state` | The state bubble |
| `show_settings_button` | Settings gear in the header (replaces the one core moved to the sidebar footer); hidden automatically when admin settings are disabled |
| `state_style` | `badge` (bordered pill, the old core look), `text` (no border), `dot` (dot only, state on hover) |
| `hide_state_when_idle` | Hide the bubble while nothing is happening |
| `header_slot` | `right` (with the header controls), `center` (the strip just before that cluster) or `left` (next to the title) |
| `cluster_order` | CSS flex `order` inside the header cluster: `-1` before the other module buttons, `0` default (alphabetical), `100`+ after chat-pro (which pins itself at `99`) |
| `element_order` | `state_first` or `model_first`, when both are shown |

### About "before / after the slot"

A module renders *inside* the slot that calls it, so it cannot place itself before or after that
slot — the available knobs are **which** slot (`left()` / `center()` / `right()`, all called by this
module's header shell) and the order of the two elements. When several modules contribute to the same
slot, their order is alphabetical by module name. `center()` renders in the strip just before the
right cluster, not at the screen centre: the title owns that spot.

## How it plugs in

- `webui/templates/chat/index.html` → `{% macro below_header() %}`. Core calls
  `{{ extension_slot("below_header") }}` as the first thing inside `#chat-window`, the spot its
  own `chat/header.html` include used to occupy. The shell keeps the `<header>` tag, so the core
  layout keeps treating it as the chat header: `#messages` runs under it (`--header-height`
  padding + negative margin), the pinned prompt sticks below it, and third-party rules like
  `#chat-window > header` keep matching.
- Inside that macro, `{{ extension_slot("left"/"center"/"right", "chat/header.html") }}` uses the
  extension system's explicit relative-path overload. The macro's own template name is
  `chat/index.html`, so without the explicit path the slot would look for `left()` in the wrong
  file — with it, every module's `chat/header.html` macros render, including this one's.
- `webui/templates/chat/header.html` → `{% macro right() %} / {% macro center() %} /
  {% macro left() %}` for the state bubble, model dropdown and settings gear. It stays
  **macros-only**: the slot call compiles it through `make_module()`, which renders its top-level
  content, so a shell living there would call the slots again and recurse.
- `webui/assets/css/chat_header.css` → a vendored copy of core's `chat/header.css` plus the
  frosted pass from `chat/frosted.css`. Selectors are wrapped in `:where(.ae-chat-header)`, which
  adds zero specificity, so the core rules stay authoritative while they exist, `responsive.css`
  keeps winning on small screens, and this file only takes over if upstream deletes them.
- `webui/assets/js/chat_header.js` → a `ResizeObserver` feeding the shell's height into
  `--header-height` and toggling `header-empty`. Core's `init.js` does the same today; both write
  the same value, so the variable keeps working either way.
- `webui/assets/css/abc_extras.css` + `webui/assets/js/abc_extras.js` → the bubble colours/styles
  and `abcExtrasState()` labels; the dropdown reuses core's `modelQuickSwitch()` component, so it
  stays in sync with the settings modal and the input bar.

## Turning it on without getting duplicates

1. Enable the module: add `abc-extras` to `user_modules.enabled` in `config.yml`, or use the
   module list in Settings (then restart — module code loads at startup).
2. Turn **off** the built-in switcher, `channels.webui.enable_model_switcher`, otherwise the
   input bar keeps its own dropdown and you end up with two.
3. `channels.webui.enable_thinking_toggle` can stay off; this module does not touch it.

If upstream ever ships its own header again, set `show_chat_header` off — otherwise the page
carries two bars.

No AI tools, no routes, no storage — pure UI.
