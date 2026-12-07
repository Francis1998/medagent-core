"""Render the two README recordings from their captured text panels (requires Pillow).

Run from the repository root: python scripts/render_readme_demos.py
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image
from render_transcript_gif import render_transcript, terminal_palette, wrap_lines

ROOT = Path(__file__).resolve().parents[1]
DEMOS = {
    "fhir-screen-review": "MCP | Synthetic FHIR export",
    "cds-order-coverage": "CDS Hooks | Synthetic order-sign",
}


def render(name: str, title: str) -> None:
    """Use a complete transcript panel as the first frame, also readable with motion paused."""
    transcript = (ROOT / "docs" / "guides" / f"{name}.txt").read_text(encoding="utf-8")
    panels = [panel.splitlines() for panel in transcript.strip().split("\n\n")]
    cols = 76
    rows = max(len(wrap_lines(panel, cols)) for panel in panels)
    frames: list[Image.Image] = []
    with TemporaryDirectory() as tmp:
        frame = Path(tmp) / "panel.gif"
        for i, panel in enumerate(panels, start=1):
            render_transcript(
                panel,
                frame,
                title=f"{title} | {i}/{len(panels)} | Research only",
                cols=cols,
                rows=rows,
                font_size=20,
                type_steps=1,
                block_output=True,
                fixed_palette=True,
            )
            with Image.open(frame) as image:
                image.seek(image.n_frames - 1)
                frames.append(image.convert("RGB").quantize(palette=terminal_palette()))
    frames[0].save(
        ROOT / "assets" / f"{name}.gif",
        save_all=True,
        append_images=frames[1:],
        duration=5000,
        loop=0,
        disposal=1,
    )


if __name__ == "__main__":
    for demo, label in DEMOS.items():
        render(demo, label)
