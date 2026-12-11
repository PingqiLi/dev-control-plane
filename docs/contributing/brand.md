# DCP TaskBoard Brand & Visual Guidelines

DCP TaskBoard is a multi-project development control plane and multi-agent delivery board. On desktop, it uses a three-pane App Shell (project and view navigation on the left with 15px `1.5px`-stroke inline SVG icons, a zero-horizontal-scroll four-column board with one-click dense list and DAG views in the center, and a split/overlay detail inspector on the right); on mobile, it adapts cleanly to a single-column flow with a native drawer. Project Settings, System Runtime, and the Task Detail A2A wake timeline share the same visual language.

The visual system follows **Monochrome Slate & Signal** — 95% crisp neutral slate surfaces paired with high-contrast primary controls and restrained semantic signal colors. Typography uses optical weights `400 / 500 / 600` without synthetic faux-bold, `tabular-nums` for IDs and counters, and unified `8px` card / `6px` control / `5px` badge radii. Touch devices follow the OS light/dark preference unless explicitly overridden.

## Palette

| Role | Monochrome Slate Light (default) | Carbon Graphite Dark |
| --- | --- | --- |
| Canvas / Sidebar surface | `#FAFAFB` / `#F3F4F6` | `#0E1013` / `#0A0B0E` |
| Board column / Elevated card surface | `#F4F5F7` / `#FFFFFF` | `#12151A` / `#171A21` |
| Borders (default / subtle / strong) | `#E4E6EB` / `#EDEFF2` / `#CDD2DC` | `#252A34` / `#1C2029` / `#373F4E` |
| Primary / Secondary text (WCAG AA) | `#272A30` / `#58606E` | `#C9CED8` / `#8B93A3` |
| Primary action button (Ink / Snow) | `#14161A` on `#FFFFFF` | `#F4F6FA` on `#0E1013` |
| Signal accent (Teal) | `#0F766E` (`#0B5D57` text) | `#2DD4BF` (`#5EEAD4` text) |
| Brand icon obsidian backdrop | `#171A21` -> `#0E1013` | `#171A21` -> `#0E1013` |
| Done / Passed | `#15803D` (`#14532D` text) | `#4ADE80` (`#86EFAC` text) |
| Active / Parallel execution | `#2563EB` (`#1D4ED8` text) | `#60A5FA` (`#93C5FD` text) |
| Ready / Awaiting acceptance | `#B45309` (`#7C3706` text) | `#FBBF24` (`#FCD34D` text) |
| Needs decision / Alert | `#DC2626` (`#991B1B` text) | `#F87171` (`#FCA5A5` text) |

## Icon Assets

- Vector master: [assets/brand/dcp-icon.svg](../../assets/brand/dcp-icon.svg)
- Raster export: [assets/brand/dcp-icon-128.png](../../assets/brand/dcp-icon-128.png) (128x128 square, 34px corner radius = `17/64` ratio, transparent corners).
- Visual metaphor: dual parallel agent tracks (`#E4E6EB` + signal teal `#2DD4BF`) converging through a deterministic verification gate line into a single verified main-head node (`#22C55E`) over an obsidian slate tile (`#171A21 -> #0E1013`).
- Browser favicons, Apple Touch icons, and the Web App Manifest share the same dual-track gate master (128x128 PNG for browsers; 180x180 PNG for Apple Touch and Web Manifest).
