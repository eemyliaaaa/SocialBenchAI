# Shared colour palette

Use `static/css/theme.css` as the source of colour tokens across the product.

| Purpose | Colour / token |
| --- | --- |
| Primary buttons and active navigation | Indigo `#5368C5`, `--theme-primary` |
| Page canvas | Light neutral `#F5F6FA`, `--theme-background` |
| Cards and inputs | White, `--theme-paper` |
| Secondary panels | `--theme-surface` / `--theme-subtle` |
| Main text | Slate `#292D45`, `--theme-text` |
| Secondary text | `--theme-text-secondary` / `--theme-muted-ink` |
| Positive / completed / success | Shared green sentiment tokens |
| Negative / error / destructive | Shared rose sentiment tokens |
| Warning / planned / experimental | Shared amber warning tokens |
| Neutral sentiment / information | Shared blue tokens |

Pink and purple remain secondary chart / brand accents. Platform icons may retain their platform identity colours. Use dark `*-ink` tokens for status text; brighter sentiment colours are intended for charts, dots and meters. Keep written status labels so meaning does not depend on colour alone.

Calculated foreground/background contrast ratios: indigo on white 5.06:1; main slate on white 13.50:1; muted text on white 4.85:1; warning ink on warning surface 5.86:1. These checks cover these token pairs, not every rendered component or full accessibility conformance.
