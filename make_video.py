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
    block_h = lh * len(lines)
    y0 = int(H * p["cap_y"] - block_h / 2)
    y0 = max(20, min(y0, H - block_h - 40))
    pad = 28
    widest = max(d.textlength(l, font=font) for l in lines)
    d.rounded_rectangle([(W - widest) / 2 - pad, y0 - pad, (W + widest) / 2 + pad,
                         y0 + block_h + pad * 0.6], radius=30, fill=(0, 0, 0, 120))
    for i, line in enumerate(lines):
        tw = d.textlength(line, font=font)
        d.text(((W - tw) / 2, y0 + i * lh), line, font=font, fill=(255, 255, 255),
               stroke_width=5, stroke_fill=(0, 0, 0))
    if show_brand:
        bf = load_font(int(p["font"] * 0.55))
        brand = CHANNEL_NAME
        bw = d.textlength(brand, font=bf)
        by = int(H * 0.07) if W < H else int(H * 0.05)
        d.text(((W - bw) / 2, by), brand, font=bf, fill=(255, 214, 0),
               stroke_width=4, stroke_fill=(0, 0, 0))
    img.save(dst)


# ----------------------------------------------------------------- 3. voice
async def _tts(text, path, rate):
    import edge_tts
    await edge_tts.Communicate(text, VOICE, rate=rate).save(str(path))


def make_voice(text, path, mode):
    if TEST_MODE:
        dur = max(2.0, len(text.split()) / 2.6)
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
             "-q:a", "4", str(path)])
        return
    rate = "+8%" if mode == "short" else "+3%"
    for attempt in range(4):
        try:
            asyncio.run(_tts(text, path, rate))
            if path.exists() and path.stat().st_size > 1000:
                return
        except Exception as e:
            log("  tts error", e)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("Voice generation failed")


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=nw=1:nk=1", str(path)]).strip())


# ----------------------------------------------------------------- 4. video
def scene_clip(img, cap, audio, dst, W, H, idx):
    dur = duration(audio) + 0.35
    frames = int(dur * FPS) + 1
    zoom_in = idx % 2 == 0
    step = 0.12 / frames
    z = (f"min(1+{step:.6f}*on,1.12)" if zoom_in else f"max(1.12-{step:.6f}*on,1.0)")
    # gentle side drift for variety
    drift = ["iw/2-(iw/zoom/2)", "(iw-iw/zoom)*on/" + str(frames), "(iw-iw/zoom)*(1-on/" + str(frames) + ")"][idx % 3]
    vf = (f"[0:v]scale={W * 2}:{H * 2},zoompan=z='{z}':d={frames}:x='{drift}':"
          f"y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS},setsar=1[bg];"
          f"[bg][1:v]overlay=0:0:format=auto,format=yuv420p[v];"
          f"[2:a]apad=pad_dur=0.35,aresample=44100[a]")
    run(["ffmpeg", "-y", "-i", str(img), "-i", str(cap), "-i", str(audio),
         "-filter_complex", vf, "-map", "[v]", "-map", "[a]",
         "-t", f"{dur:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(dst)])


def build(mode):
    p = PROFILES[mode]
    W, H = p["W"], p["H"]
    for d in (OUT, WORK):
        d.mkdir(exist_ok=True)
        for f in d.iterdir():
            f.unlink()

    history = load_history()
    log("Writing script with Gemini...")
    data = fake_script(mode) if TEST_MODE else write_script(mode, history)
    log("Topic:", data.get("topic"), "| scenes:", len(data["scenes"]))

    base_seed = random.randint(1, 10_000_000)
    clips, last_good = [], None
    for i, sc in enumerate(data["scenes"]):
        log(f"Scene {i + 1}/{len(data['scenes'])}")
        raw, img = WORK / f"raw{i:03d}.jpg", WORK / f"img{i:03d}.jpg"
        if TEST_MODE:
            fake_image(raw, p["gen_w"], p["gen_h"], i)
            ok = True
        else:
            ok = get_image(sc["image_prompt"], raw, p["gen_w"], p["gen_h"], base_seed + i)
        if ok:
            fit_cover(raw, W, H, img)
            last_good = img
        elif last_good:
            log("  image failed, reusing previous image")
            img = last_good
        else:
            raise RuntimeError("Could not create the first image")
        cap = WORK / f"cap{i:03d}.png"
        caption_png(sc["text"], W, H, p, cap, show_brand=(mode == "short" or i == 0))
        aud = WORK / f"voice{i:03d}.mp3"
        make_voice(sc["text"], aud, mode)
        clip = WORK / f"clip{i:03d}.mp4"
        scene_clip(img, cap, aud, clip, W, H, i)
        clips.append(clip)

    lst = WORK / "list.txt"
    lst.write_text("".join(f"file '{c.name}'\n" for c in clips))
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])

    final = OUT / "video.mp4"
    if MUSIC_FILE.exists():
        log("Adding background music")
        run(["ffmpeg", "-y", "-i", str(joined), "-stream_loop", "-1", "-i", str(MUSIC_FILE),
             "-filter_complex",
             "[1:a]volume=0.10[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]",
             "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
             "-movflags", "+faststart", str(final)])
    else:
        run(["ffmpeg", "-y", "-i", str(joined), "-c", "copy", "-movflags", "+faststart", str(final)])

    # thumbnail for long videos (first scene image + title)
    if mode == "long":
        thumb = Image.open(WORK / "img000.jpg").convert("RGB").resize((1280, 720), Image.LANCZOS)
        cap = WORK / "thumbcap.png"
        caption_png(data["title"].upper(), 1280, 720, dict(font=78, cap_y=0.5), cap, False)
        thumb.paste(Image.open(cap), (0, 0), Image.open(cap))
        thumb.save(OUT / "thumbnail.jpg", quality=92)

    tags = [t.strip().lstrip("#") for t in data.get("tags", []) if t.strip()]
    meta = {"mode": mode, "topic": data.get("topic", ""), "title": data["title"][:100],
            "description": data.get("description", ""), "tags": tags,
            "seconds": round(duration(final), 1)}
    (OUT / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
    (OUT / "title.txt").write_text(meta["title"])
    (OUT / "upload_text.txt").write_text(
        f"TITLE:\n{meta['title']}\n\nDESCRIPTION:\n{meta['description']}\n\n"
        f"TAGS:\n{', '.join(tags)}\n")
    history.append(meta["topic"])
    save_history(history)
    log(f"DONE: {final} ({meta['seconds']} s)")


# ----------------------------------------------------------------- 5. telegram
def notify(link):
    if not (TG_TOKEN and TG_CHAT):
        log("Telegram not set up, skipping")
        return
    meta = json.loads((OUT / "meta.json").read_text())
    api = f"https://api.telegram.org/bot{TG_TOKEN}"
    kind = "🎬 New SHORT" if meta["mode"] == "short" else "🎥 New LONG video"
    video = OUT / "video.mp4"
    if video.stat().st_size < 49 * 1024 * 1024:
        with open(video, "rb") as f:
            r = requests.post(f"{api}/sendVideo", timeout=600,
                              data={"chat_id": TG_CHAT, "caption": f"{kind} ({meta['seconds']} s)",
                                    "supports_streaming": "true"},
                              files={"video": f})
        log("Telegram video:", r.status_code, r.text[:200])
    thumb = OUT / "thumbnail.jpg"
    if thumb.exists():
        with open(thumb, "rb") as f:
            requests.post(f"{api}/sendPhoto", data={"chat_id": TG_CHAT, "caption": "Thumbnail"},
                          files={"photo": f}, timeout=120)
    # each piece as its own message so it is easy to copy on the phone
    msgs = [f"{kind}\nDownload (HD): {link}",
            "TITLE 👇", meta["title"],
            "DESCRIPTION 👇", meta["description"],
            "TAGS 👇", ", ".join(meta["tags"])]
    for m in msgs:
        requests.post(f"{api}/sendMessage", timeout=60,
                      data={"chat_id": TG_CHAT, "text": m[:4000], "disable_web_page_preview": "true"})


# ----------------------------------------------------------------- 6. youtube (optional)
def upload():
    if os.getenv("AUTO_UPLOAD", "").lower() != "true":
        log("AUTO_UPLOAD is not true, skipping YouTube upload")
        return
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build as gbuild
    from googleapiclient.http import MediaFileUpload
    creds = Credentials(None, refresh_token=os.environ["YT_REFRESH_TOKEN"],
                        client_id=os.environ["YT_CLIENT_ID"],
                        client_secret=os.environ["YT_CLIENT_SECRET"],
                        token_uri="https://oauth2.googleapis.com/token",
                        scopes=["https://www.googleapis.com/auth/youtube.upload"])
    yt = gbuild("youtube", "v3", credentials=creds)
    meta = json.loads((OUT / "meta.json").read_text())
    body = {"snippet": {"title": meta["title"], "description": meta["description"],
                        "tags": meta["tags"][:30], "categoryId": "15"},  # 15 = Pets & Animals
            "status": {"privacyStatus": os.getenv("YT_PRIVACY", "public"),
                       "selfDeclaredMadeForKids": False}}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(OUT / "video.mp4"), resumable=True,
                                                        chunksize=8 * 1024 * 1024))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    vid = resp["id"]
    log("Uploaded: https://youtu.be/" + vid)
    thumb = OUT / "thumbnail.jpg"
    if thumb.exists():
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumb))).execute()
        except Exception as e:
            log("thumbnail not set (verify phone number on channel):", e)


# ----------------------------------------------------------------- 7. veo prompt mode
VEO_STYLE = ("Cinematic nature documentary style, ultra realistic, natural lighting, "
             "smooth camera movement, vertical 9:16 framing, 8 seconds. "
             "No on-screen text, no subtitles, no captions, no watermark.")


def veo_pack():
    """Write a script split into 8-second Veo clips and send each prompt to Telegram."""
    OUT.mkdir(exist_ok=True)
    history = load_history()
    used = ", ".join(history[-300:]) or "none yet"
    clips = os.getenv("VEO_CLIPS", "5")
    prompt = f"""You are the head writer of the YouTube channel "{CHANNEL_NAME}" (amazing animal facts for teens and adults in the USA, UK, Canada and Australia).

Write ONE YouTube Short about ONE surprising animal fact that makes people say "WOW". It will be made from exactly {clips} separate 8-second clips generated by Google Veo 3.1, which creates video AND audio (including a voiceover) from a text prompt.

RULES
- Only well-established, scientifically accurate facts. No made-up numbers.
- Clip 1 is a scroll-stopping hook. Last clip asks viewers to comment and says "Follow for more wild facts!"
- Each clip's narration: 14 to 18 words maximum (it must fit in 8 seconds), simple energetic American English.
- Each veo_prompt must be fully self-contained (Veo does not remember other clips): describe the animal, what it does, the setting, the camera shot, and the lighting. Keep the same animal, look and setting details in every clip so the clips match.
- End every veo_prompt with exactly: Voiceover (excited American male documentary narrator): "<the narration>". Then add: {VEO_STYLE}
- Do NOT repeat these already-used topics: {used}
- Title max 70 characters, curiosity-driven, ends with #Shorts. Description: 2-3 sentences + subscribe line + 5 hashtags. 15 tags.

Return ONLY JSON:
{{"topic": "...", "title": "...", "description": "...", "tags": ["..."],
  "clips": [{{"narration": "...", "veo_prompt": "..."}}]}}"""
    data = gemini(prompt)
    clips_list = [c for c in data.get("clips", []) if c.get("veo_prompt")]
    if len(clips_list) < 3:
        raise RuntimeError("Gemini returned too few clips: " + json.dumps(data)[:400])
    tags = [t.strip().lstrip("#") for t in data.get("tags", []) if t.strip()]
    meta = {"mode": "veo", "topic": data.get("topic", ""), "title": data["title"][:100],
            "description": data.get("description", ""), "tags": tags,
            "clips": clips_list}
    (OUT / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
    (OUT / "title.txt").write_text(meta["title"])
    lines = [f"TITLE:\n{meta['title']}\n\nDESCRIPTION:\n{meta['description']}\n\nTAGS:\n{', '.join(tags)}\n"]
    for i, c in enumerate(clips_list, 1):
        lines.append(f"\nCLIP {i} PROMPT:\n{c['veo_prompt']}\n")
    (OUT / "upload_text.txt").write_text("\n".join(lines))
    history.append(meta["topic"])
    save_history(history)
    log("Veo pack ready:", meta["title"])

    if not (TG_TOKEN and TG_CHAT):
        log("Telegram not set up; prompts saved in output/upload_text.txt")
        return
    api = f"https://api.telegram.org/bot{TG_TOKEN}"
    msgs = [f"🎬 Aaj ka Veo Short: {meta['topic']}\n{len(clips_list)} clips. Har CLIP prompt copy karke "
            f"Google Flow mein paste kijiye (Veo 3.1 Fast, 9:16, output 1).",
            "TITLE 👇", meta["title"], "DESCRIPTION 👇", meta["description"],
            "TAGS 👇", ", ".join(tags)]
    for i, c in enumerate(clips_list, 1):
        msgs += [f"CLIP {i} 👇", c["veo_prompt"]]
    for m in msgs:
        requests.post(f"{api}/sendMessage", timeout=60,
                      data={"chat_id": TG_CHAT, "text": m[:4000], "disable_web_page_preview": "true"})
        time.sleep(1)


# ----------------------------------------------------------------- main
if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "short"
    if cmd in PROFILES:
        if not TEST_MODE and not GEMINI_KEY:
            sys.exit("GEMINI_API_KEY secret is missing")
        build(cmd)
    elif cmd == "veo":
        if not GEMINI_KEY:
            sys.exit("GEMINI_API_KEY secret is missing")
        veo_pack()
    elif cmd == "notify":
        notify(sys.argv[2] if len(sys.argv) > 2 else "")
    elif cmd == "upload":
        upload()
    else:
        sys.exit(__doc__)
