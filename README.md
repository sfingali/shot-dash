# Shot Dash

> A storyboard dashboard for film directors — generate, review, and version your shots from a single page, with your data living in plain CSV.

Shot Dash is a dark-themed, single-page storyboard tool built entirely from the Python standard library and vanilla JavaScript. No frameworks, no build step, no database server — just one Python file, one HTML file, and CSV as your source of truth.

<!--
Suggested badges (add once hosted / published):
  • Python 3.13+          • Zero runtime dependencies (stdlib only)
  • License: MIT          • Single-file server (~8k LOC)
  • Optional: Pillow      • OpenAI GPT Image 2 / GPT-4o Vision
-->

![Grid view](docs/screenshots/01-grid-view.png)

## Why Shot Dash

- **Nothing to build, nothing to host.** Clone, run `python3 shot_dash.py`, open a browser. That's the whole install.
- **Your data is portable.** Storyboards and shotlists are CSV files you can diff, version-control, and open in any spreadsheet. There is no hidden database.
- **AI where it helps, out of the way where it doesn't.** Generate frames with OpenAI GPT Image 2 and describe references with GPT-4o Vision — but the app runs, browses, and organizes perfectly well without an API key.

## Features

### 🎬 Storyboard management

- **Two view modes** — a sortable, spreadsheet-style **Table Grid**, and a **Board** contact sheet with large previews, hero badges, and inline actions.
- **Image generation** — create storyboard frames with OpenAI GPT Image 2, with low / medium / high quality tiers and a per-shot cost estimate before you commit.
- **Image-to-image editing** — refine any frame with a natural-language prompt, iterating as many times as you need.
- **Non-destructive versioning** — every render is saved as `_v1`, `_v2`, … and surfaced in a clickable version strip. Nothing is ever overwritten.
- **Batch operations** — multi-select in either view to archive or duplicate in bulk; **Generate** renders the scenes you choose, with the total cost shown first.
- **Consistent characters and locations** — canonical "hero" descriptions are injected into generation prompts so recurring subjects stay visually coherent.
- **Keyboard-first workflow** — `g` generate, `e` edit, `d` duplicate, `/` search, `↑`/`↓` navigate, `?` help.

### 📜 Screenplay drafts and setups

- **Import a draft** — Storyboards › 📜 Screenplay takes a Final Draft `.fdx` (in Fade In: File › Export › Final Draft, with scene numbers on) or a `.fountain` file. A preview shows which scenes changed, were added or were cut, and which storyboards will be refreshed, before anything is written.
- **Update the draft any time** — each import is kept byte-for-byte under `projects/<name>/screenplay/drafts/`. Existing storyboards keep their images, prompts and versions; their scene text follows the new draft, and so does their location unless you edited it.
- **The draft is the canon** — scene lists, scene text, sluglines, character names and New-storyboard auto-fill all read the imported draft.
- **Suggest setups** — ✦ Setups (in the viewer, or from New storyboard) asks a text model to break a scene into only the camera setups it needs, taking existing storyboards into account. Pick, edit and add them as pending storyboards; nothing is rendered until you generate. Model: `gpt-4o`, override with `SHOTDASH_SETUP_MODEL`.

### 🖼️ Reference image library

- **Organized by type** — Characters, Locations, and Props tabs with automatic classification.
- **Fast thumbnails** — server-side Pillow thumbnails generated and cached on first access.
- **Reference generation** — produce reference images straight from hero descriptions, individually or in a per-category batch.
- **AI descriptions** — describe any reference with GPT-4o Vision and copy the result into your hero assets.
- **Ships with example metadata** — 134 hero asset definitions in `projects/the-waif/hero_assets.json` and a sample `storyboard_shots.csv`; reference images (`refs/`) and rendered frames (`frames/`) are local or generated on demand rather than bundled as binaries in git.

### 🎨 Interface and accessibility

- **Dark theme by default** — tuned with custom design tokens for edit suites and DIT carts.
- **Light theme toggle** — for on-set outdoor use, remembered via `localStorage`.
- **Touch-friendly** — iPad-ready reference-card actions, lightbox close button, and board view.
- **Accessibility-minded** — contrast-checked text, `aria-label`s on icon buttons, modal focus trapping, and `role="dialog"` support.
- **Responsive layout** — CSS Grid auto-fill from one to four columns, with a toolbar overflow menu on narrow screens.

### 🛠️ Under the hood

- **Zero runtime dependencies** — pure Python standard library (`http.server`, `csv`, `json`, `threading`) and vanilla JS. Pillow (thumbnails) and ReportLab (PDF export) are optional extras.
- **CSV-based storage** — transparent, version-controllable, and editable in any spreadsheet.
- **Aggressive image caching** — version-stamped filenames are served immutable with a one-million-year `Cache-Control` and ETag / 304 support.
- **Atomic writes** — every CSV and JSON mutation is written to a `.tmp` file and swapped in with `os.replace`, so a crash never leaves a half-written file.

## Screenshots

| Grid View | Board View |
|-----------|------------|
| ![Grid](docs/screenshots/01-grid-view.png) | ![Board](docs/screenshots/02-board-view.png) |
| Sortable data table with multi-select, viewer panel, and version-history strip | Visual contact sheet with previews, hero badges, and inline edit actions |

| References | Light Theme |
|-----------|------------|
| ![References](docs/screenshots/03-references.png) | ![Light](docs/screenshots/04-light-theme.png) |
| Categorized reference library with thumbnails, AI describe, and batch generation | On-set outdoor mode with a fully tokenized light theme |

## Quick Start

```bash
# Clone
git clone https://github.com/sfingali/shot-dash.git
cd shot-dash

# Optional: install Pillow for cached thumbnails
# (images still load at full resolution without it)
pip install Pillow

# Optional: add an OpenAI key to enable image generation
echo "OPENAI_API_KEY=sk-..." > .env

# Run
python3 shot_dash.py

# Open
open http://localhost:8090
```

That's it — no build, no bundler, no database to provision.

### CLI options

```bash
python3 shot_dash.py --public          # Bind to 0.0.0.0 (reachable on your network)
python3 shot_dash.py --port 3000       # Serve on a custom port
python3 shot_dash.py --csv path.csv    # Override the storyboard CSV path
python3 shot_dash.py --frames-dir /... # Override the frames directory
```

Path overrides (`--csv`, `--frames-dir`, and friends) apply to the running session only and are never baked into `project.json`.

## Project Structure

```
shot-dash/
├── shot_dash.py          # ~7,951 lines — Python stdlib HTTP server
├── index.html            # ~6,562 lines — single-page app (6 script blocks, shared scope)
├── shotdash_mcp.py       # ~646 lines — stdio MCP server for agents
├── shotdash_v2/          # Prompt system v2 schema, resolver, and compiler
├── docs/
│   └── screenshots/      # Documentation screenshots
├── storyboard_shots.csv  # Example storyboard CSV (default for a fresh clone)
├── projects/             # Per-project data
│   └── the-waif/         # Example project
│       ├── project.json        # (created on first run)
│       ├── hero_assets.json    # 134 hero entries with descriptions
│       ├── shotlist.csv        # (created on first run)
│       ├── frames/             # Generated storyboard frames (created on first run)
│       ├── refs/               # Reference images (created on first run)
│       ├── presentations.json  # Presentation decks
│       └── exports/            # Exported presentation PDFs
├── backups/              # Auto-backups (shotlist every 10 min; CSV before each write)
└── .env                  # OpenAI API key (optional)
```

## Agents (MCP)

`shotdash_mcp.py` is an MCP server so an agent (Hermes, Claude Desktop, Claude Code) can work with a running Shot Dash. It talks only to Shot Dash's HTTP API, never to the project files, and has no dependencies beyond Python 3.

Hermes Agent — add to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  shotdash:
    command: "python3"
    args: ["/path/to/shot-dash/shotdash_mcp.py", "--url", "http://127.0.0.1:8090"]
```

Tools: board summary, list/get storyboards, list scenes, screenplay status/preview/import, suggest/add setups, edit a field, reorder within a scene, archive/restore, and render.

Guardrails are enforced by the server, not left to the agent:
- **Screenplay import** only for a file previewed in the same session and unchanged since.
- **Setups** are added as pending storyboards; nothing renders.
- **Rendering** is a dry run (count + estimated cost) unless `dry_run=false` and `budget_usd` covers the estimate; at most 25 per call (`--max-generate`).
- **No deletes** — archive is the only removal and it's undoable. Shot numbers and file names can't be edited.

`--read-only` exposes only the read tools (render stays dry-run only). Point `--url` at another instance (e.g. `:8091`) to drive it instead.

## Keyboard Shortcuts

| Key | Action |
|-----|--------|
| `↑` `↓` | Navigate between storyboards |
| `a` | Approve selected |
| `g` | Generate / regenerate |
| `e` | Edit image |
| `d` | Duplicate |
| `/` | Focus the search filter |
| `?` | Show all shortcuts |
| `Esc` | Close any dialog |

## Data Model

Storyboards live in a CSV with these columns:

`output_file`, `scene_number`, `shot_number`, `status`, `curated_description`, `hero_tags`, `verbatim_instructions`, `lens`, `generation_method`, `quality`, `estimated_cost`, `prompt`, `version_history`, `source_frame`, `iteration_count`, `endpoint`, `edit_suffix`

A few fields carry more weight than the rest:

- **`output_file` is the identity.** It's the immutable unique key, version-stamped (`_v1`, `_v2`, …). Renders never overwrite it.
- **`hero_tags`** — a comma-separated list of hero IDs whose visual descriptions are injected into the generation prompt.
- **`version_history`** — a JSON-encoded list of the shot's previous filenames.
- **`curated_description`** — the final prompt sent to the image model, assembled from the verbatim instructions, hero descriptions, and house style.

## API

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/shots` | GET | List all storyboards |
| `/api/create` | POST | Create a new storyboard |
| `/api/generate` | POST | Generate an image for a storyboard |
| `/api/edit` | POST | Image-to-image edit |
| `/api/update` | POST | Update shot fields |
| `/api/reorder` | POST | Reorder shots |
| `/api/duplicate` | POST | Duplicate a shot |
| `/api/export` | GET | Export as CSV / JSON |
| `/api/thumb/frame/<path>` | GET | 200px thumbnail (cached) |
| `/api/preview/frame/<path>` | GET | 600px preview |
| `/api/frame/<path>` | GET | Full-resolution image |
| `/api/ref/<path>` | GET | Reference image |
| `/api/describe_ref` | POST | Describe an image with GPT-4o Vision |
| `/api/generate_from_hero` | POST | Generate a reference from a hero description |
| `/api/hero_create` | POST | Create a hero asset |
| `/api/hero_update` | POST | Update a hero asset |
| `/api/health` | GET | Health check |

## Architecture Notes

- **Disciplined locking.** Three locks guard mutable state — `CSV_LOCK` (shots), `SHOTLIST_LOCK` (shotlist), and `HEROES_LOCK` (`hero_assets.json`). Slow API calls always run *outside* a lock, and no two locks are ever held at once, so the server stays deadlock-free under concurrent requests.
- **Overwrite guards.** Every `open(..., "wb")` path first checks `os.path.exists()`. Version bumps prevent collisions by design; the guard is a second line of defense against races.
- **Atomic writes.** All CSV and JSON mutations go through `.tmp` + `os.replace()`, so an interrupted write can never corrupt your data.
- **Session-only overrides.** CLI path flags apply per-session; `api_project_update` persists on-disk settings without leaking CLI overrides into `project.json`.
- **UTF-8 everywhere.** All file I/O explicitly sets `encoding="utf-8"`, keeping behavior identical across locales.

## License

Released under the MIT License.
