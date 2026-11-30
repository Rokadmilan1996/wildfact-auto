#!/usr/bin/env python3
"""
WildFact Official - automatic animal-facts video maker.

What it does (one run = one video):
  1. Gemini (free API) writes the script + title + description + tags
  2. Pollinations (free) draws one cartoon image per scene
  3. Edge TTS (free) records the English voiceover
  4. FFmpeg builds an HD video (zoom effect + captions)
  5. The video is sent to your Telegram (and optionally uploaded to YouTube)

Usage:
  python make_video.py short        -> one YouTube Short (1080x1920, ~40-55 sec)
  python make_video.py long         -> one long video   (1920x1080, ~7-9 min)
  python make_video.py veo          -> Veo prompts + title/description/tags to Telegram
                                       (you make the real video in Google Flow)
  python make_video.py notify URL   -> send the finished video + text to Telegram
  python make_video.py upload       -> upload to YouTube (only if AUTO_UPLOAD=true)
"""

import asyncio
import json
import os
import random
import re
import subprocess
import sys
import textwrap
import time
import urllib.parse
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# ----------------------------------------------------------------- settings
ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
WORK = ROOT / "work"
HISTORY_FILE = ROOT / "history.json"
MUSIC_FILE = ROOT / "music.mp3"          # optional: add your own royalty-free track

CHANNEL_NAME = os.getenv("CHANNEL_NAME", "WildFact Official")
VOICE = os.getenv("TTS_VOICE", "en-US-AndrewNeural")
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = [m for m in [
    os.getenv("GEMINI_MODEL", "").strip(),
    "gemini-3.6-flash",
    "gemini-flash-latest",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
] if m]
POLLI_KEY = os.getenv("POLLINATIONS_API_KEY", "").strip()
CF_ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TEST_MODE = os.getenv("TEST_MODE") == "1"   # offline test: no APIs called

FPS = 30
FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
]

PROFILES = {
    "short": dict(W=1080, H=1920, gen_w=768, gen_h=1344, scenes="7 to 9",
                  words="110 to 140", font=72, cap_y=0.60, aspect="vertical 9:16"),
    "long": dict(W=1920, H=1080, gen_w=1344, gen_h=768, scenes="45 to 55",
                 words="1100 to 1300", font=56, cap_y=0.80, aspect="horizontal 16:9"),
}

IMAGE_STYLE = ("cute colorful 3D cartoon illustration, Pixar-like animal character, "
               "bright natural lighting, vibrant colors, highly detailed, "
               "no text, no letters, no watermark")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr[-3000:])
        raise RuntimeError("command failed: " + " ".join(cmd[:4]))
    return r.stdout


# ----------------------------------------------------------------- history
def load_history():
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text())
        except Exception:
            pass
    return []


def save_history(items):
    HISTORY_FILE.write_text(json.dumps(items[-1000:], indent=1))


# ----------------------------------------------------------------- 1. script
def gemini(prompt):
    last_err = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 1.0, "responseMimeType": "application/json"},
        }
        for attempt in range(2):
            try:
                r = requests.post(url, json=body, timeout=120,
                                  headers={"x-goog-api-key": GEMINI_KEY})
                if r.status_code in (400, 403, 404, 429):
                    last_err = f"{model}: {r.status_code} {r.text[:150]}"
                    log("  Gemini", last_err)
                    break                       # quota / not available -> next model now
                if r.status_code in (500, 503):
                    last_err = f"{model}: {r.status_code}"
                    time.sleep(15)
                    continue
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(json)?|```$", "", text.strip()).strip()
                log("Gemini model used:", model)
                return json.loads(text)
            except (ValueError, KeyError) as e:
                last_err = f"{model}: bad answer {e}"
            except requests.RequestException as e:
                last_err = f"{model}: {e}"
                time.sleep(10)
    raise RuntimeError("Gemini failed. Last error: " + str(last_err))


def write_script(mode, history):
    p = PROFILES[mode]
    used = ", ".join(history[-300:]) or "none yet"
    if mode == "short":
        task = (
            "Write ONE YouTube Short about ONE surprising animal. Pick an animal or a fact "
            "that makes people say 'WOW' (weird abilities, records, strange behaviour). "
            "Scene 1 must be a scroll-stopping hook question or shocking statement (max 12 words). "
            "Last scene: a short question asking viewers to comment, then 'Follow for more wild facts!'"
        )
    else:
        task = (
            "Write ONE long YouTube video (about 8 minutes) as a countdown list, for example "
            "'10 Animals With Superpowers' or '12 Deadliest Ocean Creatures'. Start with a strong hook, "
            "then a short intro, then each item (animal name + 3-4 scenes of facts), then an outro "
            "asking viewers to subscribe and comment."
        )
    prompt = f"""You are the head writer of the YouTube channel "{CHANNEL_NAME}" (amazing animal facts for a general audience of teens and adults in the USA, UK, Canada and Australia).

{task}

STRICT RULES
- Only use well-established, scientifically accurate facts. No made-up numbers. If unsure, leave it out.
- Simple, energetic American English. Short sentences. Total narration: {p['words']} words.
- {p['scenes']} scenes. Each scene: narration of 1-2 sentences (max 28 words).
- Each scene needs an image_prompt describing exactly what to show for that sentence (the animal, its action, the setting), {p['aspect']} composition, the animal clearly visible. Never ask for text inside the image.
- Do NOT repeat these already-used topics: {used}
- Title: catchy, curiosity-driven, max 70 characters, no clickbait lies{', end it with #Shorts' if mode == 'short' else ''}.
- Description: 2-3 engaging sentences + a subscribe line + 5 relevant hashtags.
- Tags: 15 relevant search tags.

Return ONLY valid JSON in this exact shape:
{{
  "topic": "short unique topic name, e.g. 'axolotl regeneration'",
  "title": "...",
  "description": "...",
  "tags": ["...", "..."],
  "scenes": [{{"text": "narration", "image_prompt": "visual description"}}]
}}"""
    data = gemini(prompt)
    scenes = [s for s in data.get("scenes", []) if s.get("text") and s.get("image_prompt")]
    if len(scenes) < 4:
        raise RuntimeError("Script too short, Gemini answer: " + json.dumps(data)[:500])
    data["scenes"] = scenes
    return data


def fake_script(mode):
    n = 6 if mode == "short" else 12
    return {
        "topic": f"test topic {random.randint(1, 9999)}",
        "title": "Test: This Frog Can Freeze Solid and Come Back to Life! #Shorts",
        "description": "Test description.\nSubscribe for more!\n#animals #facts",
        "tags": ["animal facts", "wood frog"],
        "scenes": [{"text": f"Scene number {i + 1}. The wood frog can freeze solid in winter "
                            f"and wake up again in spring!", "image_prompt": "a frog"}
                   for i in range(n)],
    }


# ----------------------------------------------------------------- 2. images
def cloudflare_image(full, path, seed):
    """Cloudflare Workers AI (free daily allowance) - FLUX schnell."""
    import base64
    for attempt in range(3):
        try:
            r = requests.post(
                f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/"
                "@cf/black-forest-labs/flux-1-schnell",
                headers={"Authorization": f"Bearer {CF_TOKEN}"},
                json={"prompt": full[:2000], "steps": 8, "seed": seed}, timeout=120)
            data = r.json()
            if r.status_code == 200 and data.get("result", {}).get("image"):
                path.write_bytes(base64.b64decode(data["result"]["image"]))
                Image.open(path).verify()
                return True
            log(f"  cloudflare HTTP {r.status_code}: {str(data.get('errors'))[:200]}")
        except Exception as e:
            log("  cloudflare error", e)
        time.sleep(5 * (attempt + 1))
    return False


def get_image(prompt, path, gen_w, gen_h, seed):
    full = f"{prompt}, {IMAGE_STYLE}"
    # 1) Cloudflare first when it is set up (fast and reliable)
    if CF_ACCOUNT and CF_TOKEN and cloudflare_image(full, path, seed):
        return True
    # 2) Pollinations (needs a key with credits; the free no-key tier often refuses)
    q = urllib.parse.quote(full[:900])
    tries = []
    if POLLI_KEY:
        tries.append(("pollinations",
                      f"https://gen.pollinations.ai/image/{q}?model=flux&width={gen_w}"
                      f"&height={gen_h}&seed={seed}&nologo=true&key={POLLI_KEY}", 0))
    tries.append(("pollinations-free",
                  f"https://image.pollinations.ai/prompt/{q}?width={gen_w}&height={gen_h}"
                  f"&seed={seed}&nologo=true&model=flux", 16))
    for name, url, wait in tries:
        for attempt in range(2):
            try:
                r = requests.get(url, timeout=90)
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                    path.write_bytes(r.content)
                    Image.open(path).verify()
                    if wait:
                        time.sleep(wait)
                    return True
                log(f"  {name} HTTP {r.status_code}")
            except Exception as e:
                log(f"  {name} error {e}")
            time.sleep(10)
    return False


def fake_image(path, w, h, i):
    colors = [(46, 125, 50), (255, 160, 0), (2, 119, 189), (142, 36, 170), (216, 67, 21)]
    c = colors[i % len(colors)]
    img = Image.new("RGB", (w, h), c)
    d = ImageDraw.Draw(img)
    for k in range(0, max(w, h), 60):
        d.line([(k, 0), (0, k)], fill=tuple(min(255, x + 40) for x in c), width=8)
    d.ellipse([w * .3, h * .3, w * .7, h * .55], fill=(255, 255, 255))
    img.save(path)


def fit_cover(src, W, H, dst):
    img = Image.open(src).convert("RGB")
    scale = max(W / img.width, H / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    left, top = (img.width - W) // 2, (img.height - H) // 2
    img = img.crop((left, top, left + W, top + H))
    img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=60, threshold=2))
    img.save(dst, quality=95)


# ----------------------------------------------------------------- captions
def load_font(size):
    for f in FONT_PATHS:
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def caption_png(text, W, H, p, dst, show_brand):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    font = load_font(p["font"])
    max_w = W * 0.86
    # wrap words to width
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) <= max_w:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lh = int(p["font"] * 1.25)
    block_h = lh
