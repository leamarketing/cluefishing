"""Generate the images a weekly edition's PR asks for, and add them to its pages.

The PR description holds a table with one row per story: filename, what the
photo should show, English alt text, Norwegian alt text. Nothing is paid for
until the table and the pages have been checked against each other, and each
image gets one API call with no retry.
"""

import argparse
import base64
from dataclasses import dataclass
from html import escape
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen


MAX_IMAGES = 5
MAX_BYTES = 150 * 1024
SIZE = (1280, 400)
# gpt-image-1 was shut down on 23 October 2026. A request that still names it
# fails before any paid call, with the replacement in the error.
DEFAULT_MODEL = "gpt-image-2"
RETIRED_MODELS = {
    "gpt-image-1": "GPT Image 1 was shut down on 23 October 2026",
    "gpt-image-1-mini": "GPT Image 1 mini is retired with GPT Image 1",
    "dall-e-2": "DALL-E 2 was retired on 12 May 2026",
    "dall-e-3": "DALL-E 3 was retired on 12 May 2026",
}
FILENAME = re.compile(r"news/images/(\d{4}-\d{2}-\d{2})-(\d{2})-[a-z0-9-]+\.webp")
CARD = re.compile(r'<div class="news-item">.*?(?=<div class="news-item">|<div class="news-foot">|<footer|\Z)', re.S)
SOURCED = re.compile(r'<a [^>]*class="source"[^>]*href="https?://')
NOTES = {
    "en": "Topic illustrations: generated with an AI image tool, then cropped.",
    "no": "Tematiske illustrasjoner: generert med et AI-billedverktøy, og deretter beskåret.",
}
NOTE_STYLE = 'class="mono" style="font-size:12px; color:var(--ink-soft); margin-top:14px;"'
PROMPT = (
    "Editorial news photograph, realistic and unposed, natural light. {scene} "
    "Wide composition with everything important in the middle horizontal band, "
    "because the top and bottom will be cropped away. No readable text, letters, "
    "numbers, logos or watermarks anywhere in the picture."
)


@dataclass
class Row:
    path: str
    scene: str
    alt_en: str
    alt_no: str


def parse_brief(body):
    """Return the image rows from a PR description, in story order."""
    rows = []
    for line in body.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and FILENAME.fullmatch(cells[0].strip("`")):
            rows.append(Row(cells[0].strip("`"), *cells[1:]))
    return rows


def check_brief(rows):
    """Reject a brief that could not produce a valid edition. Returns the edition date."""
    if not rows:
        raise ValueError("no image table found in the PR description")
    if len(rows) > MAX_IMAGES:
        raise ValueError(f"{len(rows)} images requested, the limit is {MAX_IMAGES}")
    dates = {FILENAME.fullmatch(row.path).group(1) for row in rows}
    if len(dates) != 1:
        raise ValueError(f"the table mixes editions: {sorted(dates)}")
    for number, row in enumerate(rows, 1):
        if FILENAME.fullmatch(row.path).group(2) != f"{number:02d}":
            raise ValueError(f"{row.path} should be story {number:02d}")
        if not (row.scene and row.alt_en and row.alt_no):
            raise ValueError(f"{row.path} has an empty cell in the table")
    return dates.pop()


def add_images(text, tags):
    """Put one image tag before the headline of each sourced story."""
    position = [0]

    def edit(match):
        card = match.group(0)
        if not SOURCED.search(card):
            return card
        if "news-art" in card:
            raise ValueError("a story already has an image")
        position[0] += 1
        if position[0] > len(tags):
            return card
        tag = tags[position[0] - 1]
        newline = "\r\n" if "\r\n" in card else "\n"
        return re.sub(r"([ \t]*)<h3", lambda m: f"{m.group(1)}{tag}{newline}{m.group(1)}<h3", card, count=1)

    result = CARD.sub(edit, text)
    if position[0] != len(tags):
        raise ValueError(f"the page has {position[0]} sourced stories, the table has {len(tags)} rows")
    return result


def patch_edition(text, rows, language, prefix):
    tags = []
    for number, row in enumerate(rows):
        alt = escape(row.alt_en if language == "en" else row.alt_no, quote=True)
        lazy = 'loading="lazy" decoding="async" ' if number else ""
        src = prefix + row.path.removeprefix("news/images/")
        tags.append(f'<img {lazy}class="news-art" src="{src}" alt="{alt}" width="1280" height="400">')
    text = add_images(text, tags)
    lead = f"https://cluefishing.com/{rows[0].path}"
    text, count = re.subn(r'(<meta (?:property="og:image"|name="twitter:image") content=")[^"]*(")',
                          rf"\g<1>{lead}\g<2>", text)
    if count != 2:
        raise ValueError("expected one og:image and one twitter:image tag")
    if NOTES[language] not in text:
        text, count = re.subn(r'(<footer>.*?)(\s*<a href="index\.html">)', rf"\g<1> {NOTES[language]}\g<2>", text, count=1, flags=re.S)
        if count != 1:
            raise ValueError("could not find the edition footer")
    return text


def patch_homepage(text, rows, language, prefix):
    tags = []
    for row in rows:
        alt = escape(row.alt_en if language == "en" else row.alt_no, quote=True)
        tags.append(f'<img class="news-art" src="{prefix}{row.path}" alt="{alt}" width="1280" height="400">')
    text = add_images(text, tags)
    if NOTES[language] not in text:
        note = f'<p {NOTE_STYLE}>{NOTES[language]}</p>'
        text, count = re.subn(r'([ \t]*)(<div class="news-foot">)', lambda m: f"{m.group(1)}{note}\n{m.group(1)}{m.group(2)}", text, count=1)
        if count != 1:
            raise ValueError("could not find the homepage news footer")
    return text


def patch_pages(root, rows, date):
    pages = {
        root / "news" / f"{date}.html": lambda t: patch_edition(t, rows, "en", "images/"),
        root / "no" / "news" / f"{date}.html": lambda t: patch_edition(t, rows, "no", "../../news/images/"),
        root / "index.html": lambda t: patch_homepage(t, rows, "en", ""),
        root / "no" / "index.html": lambda t: patch_homepage(t, rows, "no", "../"),
    }
    edited = {page: edit(page.read_bytes().decode("utf-8")) for page, edit in pages.items()}
    for page, text in edited.items():
        page.write_bytes(text.encode("utf-8"))


def to_webp(data):
    """Crop to the 16:5 band and compress until the file fits the size limit."""
    from PIL import Image

    image = Image.open(BytesIO(data)).convert("RGB")
    height = round(image.width * SIZE[1] / SIZE[0])
    top = (image.height - height) // 2
    image = image.crop((0, top, image.width, top + height)).resize(SIZE, Image.LANCZOS)
    for quality in range(82, 30, -6):
        buffer = BytesIO()
        image.save(buffer, "WEBP", quality=quality, method=6)
        if buffer.tell() <= MAX_BYTES:
            return buffer.getvalue()
    raise ValueError("could not compress the image under 150 KiB")


def resolve_model(value):
    """The model a run will call. Empty means the current default."""
    model = (value or "").strip() or DEFAULT_MODEL
    reason = RETIRED_MODELS.get(model)
    if reason:
        raise ValueError(
            f"{model} cannot be used: {reason}. "
            f"Use {DEFAULT_MODEL}, or set OPENAI_IMAGE_MODEL to a current GPT image model."
        )
    return model


def generate(scene, key, model):
    """One paid API call. Returns the raw picture bytes."""
    payload = {"model": model, "prompt": PROMPT.format(scene=scene), "size": "1536x1024", "quality": "medium", "n": 1}
    request = Request("https://api.openai.com/v1/images/generations", data=json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=300) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise ValueError(f"image API returned {exc.code}: {exc.read().decode(errors='replace')[:500]}") from exc
    return base64.b64decode(result["data"][0]["b64_json"])


def strip_brief(body):
    """Remove the missing-images section once the images exist."""
    body = re.sub(r"## Mangler bilder.*?(?=^## |\Z)", "", body, flags=re.S | re.M).lstrip()
    return re.sub(r"- \[ \] Story images[^\n]*", "- [x] Story images: generated by the news image workflow.", body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--body-file", type=Path, required=True, help="the PR description")
    parser.add_argument("--clean-body", type=Path, help="write the description without the brief here")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()

    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        print(
            "OPENAI_API_KEY is not set for this repository. "
            "The News image generation workflow cannot create the WebP files until that Actions secret exists. "
            "Add it under Settings, Secrets and variables, Actions, then rerun this workflow with the pull request number. "
            f"The default model is {DEFAULT_MODEL}. gpt-image-1 was shut down on 23 October 2026 and is rejected.",
            file=sys.stderr,
        )
        return 1
    try:
        model = resolve_model(os.environ.get("OPENAI_IMAGE_MODEL", ""))
    except ValueError as exc:
        print(f"Image generation stopped: {exc}", file=sys.stderr)
        return 1
    body = args.body_file.read_text(encoding="utf-8")
    try:
        rows = parse_brief(body)
        date = check_brief(rows)
        # Dry run against the pages, so a mismatch costs nothing.
        for page, edit in {
            args.root / "news" / f"{date}.html": lambda t: patch_edition(t, rows, "en", "images/"),
            args.root / "no" / "news" / f"{date}.html": lambda t: patch_edition(t, rows, "no", "../../news/images/"),
            args.root / "index.html": lambda t: patch_homepage(t, rows, "en", ""),
            args.root / "no" / "index.html": lambda t: patch_homepage(t, rows, "no", "../"),
        }.items():
            edit(page.read_bytes().decode("utf-8"))
        pictures = {row.path: to_webp(generate(row.scene, key, model)) for row in rows}
    except (OSError, ValueError, KeyError) as exc:
        print(f"Image generation stopped: {exc}", file=sys.stderr)
        return 1
    for path, data in pictures.items():
        (args.root / path).write_bytes(data)
        print(f"{path}: {len(data) // 1024} KB")
    patch_pages(args.root, rows, date)
    if args.clean_body:
        args.clean_body.write_text(strip_brief(body), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
