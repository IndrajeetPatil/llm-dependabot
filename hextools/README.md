# hextools

This folder contains the artwork and scripts for the hex sticker logo, the
LLM Dependabot app icon, and the GitHub social preview card.

## Generating the logo

The sticker artwork is `data.svg`, an original vector drawing in the
indrapatil.com palette: a project card whose dependency edges fan out to three
packages, one of them bumped by the agent (a teal card with an up arrow and a
sparkle). `sticker.py` is a self-contained
[uv script](https://docs.astral.sh/uv/guides/scripts/): its dependencies are
declared inline and locked in `sticker.py.lock`, and it downloads the Rubik and
Aller fonts on first run. Regenerate the images from the repository root with:

```bash
./hextools/sticker.py
```

The sticker is written to `docs/images/logo.png`, the same sticker on a square
canvas to `app/icon.png`, and a small copy to `docs/images/favicon.ico` for the
documentation site. A new icon rebuilds the app, which then needs Full Disk
Access granted again.

## Generating the social card

`social-card.R` renders `docs/images/social-card.png`, the 1280 × 640 GitHub
social preview: the sticker on paper beside the title, tagline, and URL. It
needs the Fraunces and Hanken Grotesk fonts installed. Run it after
`sticker.py` so it picks up the current sticker:

```bash
Rscript hextools/social-card.R
```

Upload the image under **Settings → General → Social preview**.
