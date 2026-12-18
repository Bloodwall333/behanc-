# Behanc design

One look for every image and message the bot sends. Reference: `reference_rank.jpg`
(the ranking timeline). Dark wine, soft glass pills, one red accent, nothing else.

## Mood

Night club after hours: deep black-wine background, warm red light bleeding from the
corners, quiet translucent pills, a single glowing focus. Minimal: no icons unless they
carry meaning, no emoji in images, no borders heavier than 1-2 px, no drop shadows
except the focus glow.

## Tokens

| Token | Value | Use |
|---|---|---|
| `bg` | `#120709` | canvas base |
| `bg_glow` | `#4a0e18` | radial light from corners (bottom-left, top-right) |
| `surface` | `#1f0e12` | resting pill / card |
| `surface_hi` | `#3b1d23` → `#2a1216` (top → bottom) | focused pill |
| `stroke` | `#3a1a20` | 1.5 px pill outline |
| `stroke_hi` | `#e0566d` | focused outline (top edge brighter) |
| `accent` | `#e8365a` | dot, progress, the one highlight |
| `glow` | `#e8365a` @ 35 % | focus glow, blur 28 px |
| `rail` | `#6a1524` | vertical timeline / dividers |
| `text` | `#f6eef0` | primary |
| `text_2` | `#a8959a` | secondary (counts, meta) |
| `text_3` | `#7d6c70` | muted labels (`RANK`, captions), letter-spaced 0.2em |

## Type

Inter, bundled in `assets/fonts` (never rely on system fonts; the tablet has none).
Bold for names and big numbers, Medium for meta, SemiBold small caps-like labels.
Scale at 1200 px width: 72 (hero number) / 48 (focus name) / 34 (name) / 26 (meta) / 16 (label).

## Shapes

- Pills: fully rounded rectangles (radius = height / 2), 132 px tall resting, 190 px focus.
- Avatars: circles, 1 px `stroke`, fallback = initials on `surface_hi`.
- Depth by blur + opacity, not by boxes: items away from focus fade (opacity 55 %,
  gaussian blur 3 px) at the edges of the canvas.
- Spacing on an 8 px grid; outer margin 48 px.

## Output

- Canvas 1200 px wide, height by content; JPEG q90 (photos) or PNG (flat).
- Render under 150 ms per image on the tablet: draw static layers once and cache them,
  quarter-size blurs, no per-pixel Python loops.

## Text messages

English only. Short lines, lowercase meta, `·` as separator. Bold only for the subject.
No emoji. No decorative borders made of characters. One idea per message.
