# Shot Dash

**A dark-themed, single-page storyboard dashboard for film directors.** Built with Python stdlib and vanilla JavaScript. No frameworks, no build step — one Python file, one HTML file, CSV as database.

![Grid view](docs/screenshots/01-grid-view.png)

## Features

### 🎬 Storyboard Management
- **Two view modes**: Table Grid (spreadsheet-style, sortable columns) and Board (visual contact sheet with large previews, hero badges, inline actions)
- **Image generation**: Generate storyboard frames via OpenAI GPT Image 2, with quality control (low/medium/high) and per-shot cost estimates
- **Image-to-image editing**: Edit existing frames with natural language prompts, multi-iteration loops
- **Version history**: Automatic versioning (_v1, _v2...) with a clickable version strip, never overwrites
- **Batch operations**: Multi-select with approve/archive/set-status in both grid and board views, "Generate All" for pending shots
- **Description enrichment**: Canonical hero descriptions inject into generation prompts for visual consistency
- **Keyboard shortcuts**: `a` approve, `g` generate, `e` edit, `d` duplicate, `/` search, `↑↓` navigate, `?` help

### 🖼️ Reference Image Library
- **Categorized references**: Characters, Locations, and Props tabs with auto-classification
- **Thumbnail generation**: Server-side Pillow thumbnails cached on first access
- **Reference generation**: Generate reference images from hero descriptions, with batch generation per category
- **GPT-4o Vision describe**: Describe any reference image with AI, copy results to hero assets
- **235+ reference images** across 47 categories

### 🎨 Visual Design
- **Dark theme** (default) with custom design tokens — designed for edit suites and DIT carts
- **Light theme** toggle for on-set outdoor use, persisted to localStorage
- **Touch-accessible**: iPad-friendly ref card actions, lightbox close button, board view
- **WCAG improvements**: Contrast-bumped text, aria-labels on emoji buttons, modal focus trapping, `role="dialog"` support
- **Responsive**: CSS Grid with auto-fill, 1-4 column layouts, toolbar overflow menu on narrow widths

### 🛠️ Technical
- **Zero dependencies**: Python stdlib (`http.server`, `csv`, `json`, `threading`), vanilla JS, Pillow for thumbnails
- **CSV-based storage**: Storyboards and shotlists as CSV files — transparent, version-controllable, spreadsheet-editable
- **1M-year image caching**: Version-stamped filenames served with `Cache-Control: immutable` + ETag/304 support
- **Atomic writes**: CSV/JSON writes go through `.tmp` + `os.replace` — no partial writes

## Screenshots

| Grid View | Board View |
|-----------|------------|
| ![Grid](docs/screenshots/01-grid-view.png) | ![Board](docs/screenshots/02-board-view.png) |
| Sortable data table with multi-select, viewer panel, version history strip | Visual contact sheet with previews, hero badges, inline approve/edit actions |

| References | Light Theme |
|-----------|------------|
| ![References](docs/screenshots/03-references.png) | ![Light](docs/screenshots/04-light-theme.png) |
| Categorized reference library with thumbnails, AI describe, batch generation | On-set outdoor mode with full tokenized light theme |

## Quick Start

```bash
# Clone
git clone https://github.com/sfingali/shot-dash.git
cd shot-dash

# Install thumbnail dependency (optional — images still load at full res without it)
pip install Pillow

# Optional: set OpenAI key for image generation
echo "OPENAI_API_KEY=sk-..." > .env

# Start server
python3 shot_dash.py

# Open in browser
open http://localhost:8090
```

### CLI Options

```bash
python3 shot_dash.py --public          # Bind to 0.0.0.0 (accessible from network)
python3 shot_dash.py --port 3000       # Custom port
python3 shot_dash.py --csv path.csv    # Override CSV path
python3 shot_dash.py --frames-dir /... # Override frames directory
```

## Project Structure

```
shot-dash/
├── shot_dash.py          # 3,426 lines — Python stdlib HTTP server
├── index.html            # 3,824 lines — Single-page app (6 script blocks, shared scope)
├── docs/
│   └── screenshots/      # Documentation screenshots
├── projects/             # Per-project data
│   └── the-waif/         # Example project
│       ├── project.json
│       ├── hero_assets.json  # 131 hero entries with descriptions
│       ├── storyboard_shots.csv
│       └── shotlist.csv
├── backups/              # Auto-backups (every 10 min for shotlist, before writes for CSV)
└── .env                  # OpenAI API key (optional)
```

## Keyboard Shortcuts

| Key | Action |
|-----|--------|
| `↑` `↓` | Navigate between storyboards |
| `a` | Approve selected |
| `g` | Generate / regenerate |
| `e` | Edit image |
| `d` | Duplicate |
| `/` | Focus search filter |
| `?` | Show all shortcuts |
| `Esc` | Close any dialog |

## Data Model

Storyboards are stored as CSV with columns: `output_file`, `scene_number`, `shot_number`, `status`, `curated_description`, `hero_tags`, `verbatim_instructions`, `lens`, `generation_method`, `quality`, `estimated_cost`, `prompt`, `version_history`, `source_frame`, `iteration_count`, `endpoint`, `edit_suffix`.

- `output_file` **is identity** — immutable unique key, version-stamped (_v1, _v2...)
- `hero_tags` — comma-separated hero IDs, injects visual descriptions into generation prompts
- `version_history` — JSON-encoded list of previous filenames
- `curated_description` — the final prompt sent to the image model (assembled from verbatim instructions + hero descriptions + house style)

## API

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/shots` | GET | List all storyboards |
| `/api/create` | POST | Create new storyboard |
| `/api/generate` | POST | Generate image for a storyboard |
| `/api/edit` | POST | Image-to-image edit |
| `/api/update` | POST | Update shot fields |
| `/api/reorder` | POST | Reorder shots |
| `/api/duplicate` | POST | Duplicate a shot |
| `/api/export` | GET | Export as CSV/JSON |
| `/api/thumb/frame/<path>` | GET | 200px thumbnail (cached) |
| `/api/preview/frame/<path>` | GET | 600px preview |
| `/api/frame/<path>` | GET | Full-resolution image |
| `/api/ref/<path>` | GET | Reference image |
| `/api/describe_ref` | POST | GPT-4o Vision describe |
| `/api/generate_from_hero` | POST | Generate reference from hero description |
| `/api/hero_create` | POST | Create hero asset |
| `/api/hero_update` | POST | Update hero asset |
| `/api/health` | GET | Health check |

## Architecture Notes

- **Lock discipline**: CSV_LOCK (shots), SHOTLIST_LOCK (shotlist), HEROES_LOCK (hero_assets.json). Slow API calls happen outside locks. No two locks are ever held simultaneously.
- **Overwrite guards**: Every `open(..., "wb")` path checks `os.path.exists()` first — version bumps prevent collisions, the guard catches races.
- **Atomic writes**: All CSV/JSON mutations write to `.tmp` then `os.replace()`. No partial writes, even on crash.
- **CLI path overrides**: `--csv`, `--frames-dir` flags apply per-session only — `api_project_update` writes on-disk settings without baking CLI overrides into `project.json`.
- **UTF-8 everywhere**: All file I/O explicitly uses `encoding="utf-8"` — safe under any locale.

## License

MIT
