# WGo CGOS Viewer

This directory contains a customized build of [WGo.js](http://wgo.waltheri.net) and small utilities for browsing SGF files on CGOS.

## Analysis mode

The game viewer automatically displays engine analysis recorded in the SGF. Available information depends on what each engine supplies. Board overlays are enabled in the main viewer and omitted from the compact game-list previews.

- **Candidate moves and variations:** **Move stats overlay** shows winrate and estimated score at candidate moves. Hover over a candidate to preview its principal variation as numbered stones. Moving the pointer away or navigating to another move clears the preview.
- **Ownership:** **Ownership overlay** shows estimated control of each intersection. The default heatmap fills adjacent cells below the stones in blue for Black and magenta for White. Stronger ownership produces a stronger tint; neutral points stay transparent. Select **Legacy ownership (black/white squares)** to use the original translucent squares above the stones, or deselect it to return to the heatmap.
- **Evaluation graphs:** Winrate and estimated score are plotted over the game, with Black's analysis in blue and White's in magenta. **Black winrate graph**, **White winrate graph**, **Black score graph**, and **White score graph** independently toggle the series. Click the graph to navigate to a move.

These display options are available in the viewer menu.

## Building

1. Install Node.js
2. Run `npm install` once to fetch the development dependencies.
3. Execute `npm run build` or simply `make` to generate the minified JavaScript in `dist/`.

## Deployment

Running `make install` copies the generated files and HTML pages into
`/home/cgosboar/public_html/` for use on the server. Set `WEB_ROOT` to install
elsewhere, for example `make install WEB_ROOT=/srv/www/cgos`.
