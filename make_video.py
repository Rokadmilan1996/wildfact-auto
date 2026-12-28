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

import shutil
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
# Gemini image models ("Nano Banana"), tried in this order
GEMINI_IMAGE_MODELS = [m for m in [
    os.getenv("GEMINI_IMAGE_MODEL", "").strip(),
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-image-preview",
    "gemini-2.5-flash-image",
] if m]
POLLI_KEY = os.getenv("POLLINATIONS_API_KEY", "").strip()
CF_ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
PIXABAY_KEY = os.getenv("PIXABAY_API_KEY", "").strip()   # optional: real animal video clips
TEST_MODE = os.getenv("TEST_MODE") == "1"   # offline test: no APIs called

FPS = 30
FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
]

PROFILES = {
    # cap_y = where the captions sit (0 = top, 1 = bottom); chunk = words shown at once
    "short": dict(W=1080, H=1920, gen_w=768, gen_h=1344, scenes="7 to 9",
                  words="110 to 140", font=88, cap_y=0.74, chunk=3,
                  aspect="vertical 9:16", ratio="9:16"),
    "long": dict(W=1920, H=1080, gen_w=1344, gen_h=768, scenes="45 to 55",
                 words="1100 to 1300", font=64, cap_y=0.84, chunk=4,
                 aspect="horizontal 16:9", ratio="16:9"),
}

IMAGE_STYLE = os.getenv("IMAGE_STYLE", "").strip() or (
    "ultra realistic wildlife photograph, National Geographic style, anatomically accurate "
    "real animal, sharp focus on the animal, natural lighting, shallow depth of field, "
    "rich colors, 4k detail, no text, no letters, no captions, no watermark, no logo")
CAPTION_HIGHLIGHT = (255, 214, 0)   # yellow colour for the word being spoken


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=900)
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
def gemini(prompt, rounds=5):
    """Try every model; if all fail (network drop, short outage, rate limit), wait and try again."""
    for rnd in range(1, rounds + 1):
        try:
            return _gemini_once(prompt)
        except RuntimeError as e:
            if rnd == rounds:
                raise
            log(f"  {e} - waiting {60 * rnd} s, then trying all models again ({rnd}/{rounds - 1})")
            time.sleep(60 * rnd)


def _gemini_once(prompt):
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


_GENERIC = {"the", "a", "an", "of", "and", "in", "on", "at", "to", "with", "that", "who", "this",
            "lost", "mystery", "mysteries", "disappearance", "disappeared", "vanished", "vanishing",
            "unsolved", "unexplained", "strange", "secret", "secrets", "shorts", "incident", "case",
            "story", "truth", "real", "history", "historical", "animal", "animals", "space", "facts",
            "fact", "why", "how", "what", "its", "his", "her", "their", "was", "were", "is", "are",
            "can", "has", "have", "from", "into", "over", "still", "most", "world", "worlds",
            # title words shared by many videos ("Can You Guess This Deadly Creature?")
            "you", "guess", "deadly", "deadliest", "creature", "creatures", "hidden", "nature",
            "earth", "which", "one", "ever", "times", "every"}


def _key_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if w not in _GENERIC and (len(w) > 2 or w.isdigit())}


def _repeat_of(data, history):
    """Return the earlier topic this draft repeats (e.g. 'flight 19' again), or None."""
    if not isinstance(data, dict):
        return None
    new = _key_words(f"{data.get('topic', '')} {data.get('title', '')}")
    for old in history:
        ok = _key_words(old)
        if ok and len(new & ok) >= min(2, len(ok)):
            return old
    return None


def narration_words(data):
    return sum(len(str(s.get("text", "")).split()) for s in data.get("scenes", [])
               if isinstance(s, dict))


def ensure_length(data, prompt, p):
    """Flash-Lite often writes too little. If the draft is clearly shorter than asked, ask once
    for a longer version of the same topic (keeps Shorts around 60-70 s)."""
    want = int(p["words"].split()[0])
    have = narration_words(data)
    if have >= want * 0.85:
        return data
    log(f"Script has {have} words, wanted {p['words']} - asking for a longer version")
    tries = 3 if want >= 600 else 1           # long videos: a 2-minute "long" video is not OK
    best = data
    for _ in range(tries):
        have = narration_words(best)
        try:
            longer = gemini(prompt + f"\n\nYour previous draft (below) has only {have} words of narration. "
                            f"Rewrite it about the SAME topic with {p['words']} words: add scenes with more "
                            f"real, vivid details. Keep every fact accurate.\n\nPrevious draft:\n"
                            + json.dumps(best))
            if (isinstance(longer, dict) and narration_words(longer) > have
                    and len(longer.get("scenes", [])) >= 4):
                log(f"  longer draft: {narration_words(longer)} words")
                best = longer
        except Exception as e:
            log("  could not get a longer draft:", e)
        if narration_words(best) >= want * 0.85:
            break
    return best


def _name_the_animal(data, at_end=False):
    """Viewers complain when a Short never says which animal it is. Normal Shorts: the common
    name (scene 'clip' name) must be spoken in the first two scenes. 'Guess the animal' Shorts:
    it must be revealed in the last scene. A short naming line is added if it is missing."""
    scenes = [x for x in data.get("scenes", []) if isinstance(x, dict)]
    name = (scenes[0].get("clip") or "").strip() if scenes else ""
    if not name or len(scenes) < 2:
        return data
    words = [w for w in re.findall(r"[a-z]+", name.lower()) if w not in NAME_EXTRAS] or \
        re.findall(r"[a-z]+", name.lower())
    nice = " ".join(w.capitalize() if w.islower() else w for w in name.split())
    if at_end:
        last = str(scenes[-1].get("text", "")).lower()
        if words and all(w in last for w in words):
            return data
        scenes[-1]["text"] = f"It's the {nice}! " + str(scenes[-1].get("text", "")).strip()
        log(f"  added the animal's name to the last scene: {nice}")
        return data
    early = " ".join(str(x.get("text", "")) for x in scenes[:2]).lower()
    if words and all(w in early for w in words):
        return data
    scenes[1]["text"] = f"This is the {nice}. " + str(scenes[1].get("text", "")).strip()
    log(f"  added the animal's name to scene 2: {nice}")
    return data



def season_rule():
    """Holiday greeting for the last scene (owner asked 21 Dec 2026). Turns itself off after 1 Jan."""
    import datetime as _dt
    t = _dt.datetime.now(_dt.timezone.utc)
    if t.month == 12 and 14 <= t.day <= 26:
        g = "Merry Christmas!"
    elif (t.month == 12 and t.day >= 27) or (t.month == 1 and t.day <= 1):
        g = "Happy New Year!"
    else:
        return ""
    return (f"- HOLIDAY: in the final scene say '{g}' just before the subscribe line, and make the viewer question "
            f"festive if it fits naturally (for example 'Which one would you want under your tree?'). "
            f"Final scene may be up to 24 words.\n")

def _write_script(mode, history):
    p = PROFILES[mode]
    # Half of the Shorts use the "guess the animal" format (name revealed in the last scene),
    # the other half name the animal at the start - compare their views after a week.
    guess = mode == "short" and random.random() < 0.5
    if guess:
        log("Format: GUESS THE ANIMAL (name revealed at the end)")
    used = ", ".join(history[-300:]) or "none yet"
    if mode == "short":
        task = (
            "Write ONE YouTube Short about ONE surprising animal. Pick an animal or a fact "
            "that makes people say 'WOW' (weird abilities, records, strange behaviour). "
            "WHAT WORKS ON THIS CHANNEL (real data): an animal DOING something shocking or "
            "dangerous - a body part used as a weapon, mind control, defying gravity, cheating "
            "death (e.g. a newt that stabs with its own ribs, a wasp that turns roaches into "
            "zombies, a goat climbing a vertical dam wall, an immortal jellyfish, a familiar-looking animal with a hidden deadly secret like the platypus venom spur or a cone snail). WHAT FAILS: "
            "'cute' or 'happiest animal' topics, and many deep-sea fish in a row. "
            "WHAT VIEWERS SEARCH NOW (YouTube Research, Dec 2026): amazing insects, the smallest "
            "insects/animals, the strongest animals, mysterious creatures, the weirdest sea creatures, "
            "and 'why does animal X do Y' explained (e.g. why even orcas avoid an animal, why a warthog "
            "lets mongooses clean it). Good angles: a strange animal BEHAVIOUR explained, or a record "
            "holder (smallest, strongest, fastest). Never claim myths are real (no 'megalodon is alive'). "
            "Pick an animal with plenty of real photos and footage (not an obscure species). "
            "VARIETY: the last topics were: " + (", ".join(history[-3:]) or "none") + ". "
            "Choose a DIFFERENT habitat and animal group than those (land/air/water, mammal/"
            "insect/reptile/bird/fish). "
            "FIRST 2 SECONDS (most viewers decide here): scene 1 is ONE punchy statement of max 10 words "
            "that names the subject and its single most shocking TRUE fact, e.g. 'This snail can kill a human in minutes.'. "
            "A statement, not a question; no setup, no 'Did you know'. Scene 2 immediately opens a "
            "question that only the last scenes answer. "
            "SHORT TITLE: max 50 characters before #Shorts. Best titles on this channel name the animal and the shocking action: 'The Wasp That Turns Roaches Into Zombies', 'The Goat That Defies Gravity to Climb', 'Nature's Wolverine Turns Its Bones Into Weapons'. Use 'The [animal] That [shocking verb]...' or '[Animal] Hides a Deadly Secret'; avoid plain 'This X Can Kill You'. "
            "one strong verb and a clear curiosity gap. "
            "BEAT STRUCTURE (follow this order, about 45-55 seconds): "
            "0-3 s: the hook (scene 1). The very first sentence must be the most shocking fact of the video, stated as a fact, "
            "never a warm-up like 'Did you know' or 'Today we meet'. Say the animal's common name in the same sentence, "
            "in the voiceover AND as on-screen text. The first image must already show the surprising ability in action. "
            "so viewers know what it is at once (many viewers asked for the name). "
            "2-8 s: open a curiosity loop about it. "
            "Every 5-6 s: a new surprise or a sharp change of pace (a new clue, a number, a question, a contrast). "
            "Around the middle: one direct question to the viewer ('Would you have guessed this?'). "
            "Near the end (last 10 s): pay off the curiosity loop with the most surprising fact. "
            "Final scene: the comment question, then 'Subscribe for more wild facts!', then the loop line. "
            "Last scene: a short question asking viewers to comment, then 'Subscribe for more wild facts!'"
        )
        if guess:
            task += (
                " FORMAT FOR THIS SHORT - 'GUESS THE ANIMAL' (this overrides the naming rules above): "
                "do NOT say or write the animal's name anywhere until the LAST scene. Scene 1 (max 10 "
                "words) is a fun challenge with its most shocking true fact, e.g. 'Can you guess which "
                "animal crushes bones with one bite?'. Middle scenes: one surprising clue per scene, "
                "from hardest to easiest, still without the name. LAST scene (under 22 words): reveal "
                "the name clearly ('It's the Tasmanian devil!'), then 'Did you guess it? Comment below!'. "
                "Do not tell viewers to 'watch till the end'. TITLE (max 50 characters, no animal name): "
                "start with 'Guess' or 'Can You Guess', e.g. 'Can You Guess This Bone-Crushing Animal?'. "
                "thumb_text must not name the animal either (it is shown on screen in the first seconds). "
                "The description may name the animal."
            )
    else:
        task = (
            "PROVEN TOPICS (these got the most views on this channel as Shorts - use at least 2 of them as items, with new facts): the hairy frog that breaks its own bones into claws, the mountain goat that climbs near-vertical cliffs, the jewel wasp that turns cockroaches into zombies, the spider-tailed horned viper with its fake-spider tail, the peregrine falcon's record dive. "
            "Write ONE long YouTube video (about 8 minutes) as a countdown list of EXACTLY 7 animals, "
            "for example '7 Animals With Superpowers', '7 Deadliest Ocean Creatures', '7 Smallest "
            "Animals on Earth', '7 Strongest Animals for Their Size', '7 Weirdest Sea Creatures' or "
            "'7 Animals Even Orcas Avoid' (these themes are what viewers search for now). Pick only "
            "well-studied, well-known animals whose facts are easy to verify. Start with a strong hook, "
            "then a short intro, then each item (animal name + 5-6 scenes of facts), then an outro "
            "asking viewers to subscribe and comment."
        )
        task += (
            " LONG-VIDEO RETENTION (people must keep watching): "
            "1) First 30 seconds: open with a short teaser of the most shocking moment of the whole "
            "list (do not say which number it is), then promise a payoff, e.g. 'and number one is the "
            "one nobody can explain'. No channel intro, no 'welcome'; the intro is at most 2 scenes. "
            "2) Order the items from good to BEST - the strongest item is always number 1, at the end. "
            "3) Each item is a mini-story: a hook line, the key facts, then a surprising twist. "
            "4) Between items, one short bridge sentence that teases the next item "
            "('but the next one is even stranger'). "
            "5) About every 45 seconds change the pace: a direct question to the viewer, a vivid "
            "comparison, or 'but here is the crazy part'. "
            "6) Never repeat a fact, never pad, never say goodbye early. Outro at most 2 scenes: a "
            "one-word question for the comments, then the subscribe line. "
            "7) Every fact must be true and checkable; if unsure, leave it out."
        )
    prompt = f"""You are the head writer of the YouTube channel "{CHANNEL_NAME}" (amazing animal facts for a general audience of teens and adults in the USA, UK, Canada and Australia).

{task}

RETENTION (very important - viewers swipe away within 2 seconds)
- Scene 1 (max 12 words, the first 3 words must already hook): open with the single most surprising TRUE detail or a direct question, right in the middle of the story. Never start with "Did you know", "Hey guys", "In this video", "Welcome" or the channel name.
- NAME THE ANIMAL: say its common name in the narration of scene 1 or scene 2 (viewers keep asking "what animal is this?"), and start the description with the animal's common name. In a list video, say each animal's name in its first scene.
- Open a curiosity loop early (for example "but the strangest part came later") and pay it off near the end, so people keep watching.
- Every scene must add a new surprising fact. No filler, no repeating, no slow introductions.
- Final scene: one short, specific question viewers can answer in one or two words (for example "Aliens, weather or human error?" or "Would you touch it - yes or no?"), then the subscribe line (these videos are on YouTube: say 'Subscribe', never 'Follow'). Keep the final scene under 20 words.
- LOOP (Shorts): after the subscribe line, end with 3-7 words that lead straight back into scene 1's first sentence (e.g. scene 1 opens 'This frog breaks its own bones' and the video ends '...because this frog...'), so the replay feels seamless and people watch twice. Never say 'watch again'.
{season_rule()}- Choose topics people already search for and talk about (famous names, places, creatures, events) and tell them from a fresh angle.
- Title: put the most famous name or keyword in it (what people would type in search) plus a curiosity gap - still 100% honest.

STRICT RULES
- Only use well-established, scientifically accurate facts. No made-up numbers. If unsure, leave it out.
- Simple, energetic American English. Short sentences. Total narration: {p['words']} words.
- {p['scenes']} scenes. Each scene: narration of 1-2 sentences (max 28 words).
- Each scene needs an image_prompt describing exactly what to show for that sentence (the animal, its action, the setting), {p['aspect']} composition, the animal clearly visible. Never ask for text inside the image.
- EVERY image_prompt must start with the exact common AND scientific name of the real animal (e.g. "Bombardier beetle (Brachinus crepitans)") and describe its true colours, body shape and size, so the picture looks like the real species. Every scene must show something different (close-up, action, habitat, predator, etc.). Avoid abstract objects (glass tubes, diagrams) - always show the real animal or its real habitat.
- Each scene also needs "clip": the animal's simple common name in 1-3 English words (e.g. "octopus", "snow leopard", "honey bee"), used to find real stock video footage of it.
- Do NOT repeat these already-used topics: {used}
- Title: catchy, curiosity-driven, max 70 characters, no clickbait lies{', end it with #Shorts' if mode == 'short' else ''}.
- Description: 2-3 engaging sentences + a subscribe line + 5 relevant hashtags.
- Tags: 15 relevant search tags.
- search_question: the exact question a curious person would type into Google about this topic (max 60 characters, e.g. 'Why do tardigrades never die?').
- related_questions: 2-3 other short questions people search that THIS script really answers (each max 60 characters).
- THUMBNAIL (very important for clicks): thumb_text = 2 to 4 shocking words in CAPITALS that create huge curiosity, like "IT SHOOTS BLOOD", "NEVER TOUCH THIS", "IT FREEZES SOLID". It must be TRUE to the video (curiosity, not lies). thumb_prompt = one dramatic image: extreme close-up of the real animal (common + scientific name) at the most shocking moment of the story, intense eyes looking at the camera, dramatic lighting, simple background, the animal filling most of the frame. thumb_text and thumb_prompt MUST be about the SAME animal (if the text says "860 VOLT SHOCK", the picture must be the electric eel, not another animal). For a long list video, use the most famous or scariest animal of the list for both.

Return ONLY valid JSON in this exact shape:
{{
  "topic": "short unique topic name, e.g. 'axolotl regeneration'",
  "title": "...",
  "description": "...",
  "search_question": "...",
  "related_questions": ["...", "..."],
  "tags": ["...", "..."],
  "thumb_text": "2-4 WORDS",
  "thumb_prompt": "...",
  "scenes": [{{"text": "narration", "clip": "animal name", "image_prompt": "visual description"}}]
}}"""
    data = gemini(prompt)
    _rejected = []
    for _rep in range(5):                 # never the same topic twice, and only animals
        same = _repeat_of(data, history)  # that have real photos (AI pictures can run out)
        if same:
            log(f"Topic repeats an earlier video ('{same}') - asking for a different one")
            _rejected.append(same)
            data = gemini(prompt + "\n\nIMPORTANT: these were ALREADY covered: "
                          + "; ".join(f"'{x}'" for x in _rejected) + ". Pick a "
                          "completely different animal and topic that is not in the used list.")
            continue
        nophoto = _without_photos(data, mode)
        if nophoto:
            log(f"Too few real photos of '{nophoto}' - asking for a better-known animal")
            data = gemini(prompt + f"\n\nIMPORTANT: there are almost no photos of '{nophoto}'. "
                          "Pick a different, better-photographed animal not in the used list.")
            continue
        break
    else:
        if _repeat_of(data, history) or _without_photos(data, mode):
            raise FactCheckFailed((data or {}).get("topic") or "repeat")
    if mode == "short" and isinstance(data, dict):
        data = _name_the_animal(data, at_end=guess)
    if mode == "long" and isinstance(data, dict):   # long lists often come out ~5 min
        data = ensure_length(data, prompt, p)
    tries = 4 if mode == "long" else 3
    for attempt in range(tries):
        if not isinstance(data, dict):
            data = {}
        scenes = [s for s in data.get("scenes", [])
                  if isinstance(s, dict) and s.get("text") and s.get("image_prompt")]
        if len(scenes) < 4:
            if attempt > 0:
                log("Re-draft came back broken, trying another animal")
                raise FactCheckFailed(data.get("topic") or data.get("title", "?"))
            raise RuntimeError("Script too short, Gemini answer: " + json.dumps(data)[:500])
        data["scenes"] = scenes
        problems = fact_check(data)
        if not problems:
            log("Fact-check: OK")
            return data
        log("Fact-check found problems:", problems)
        if attempt == tries - 1:
            break
        if mode == "long" and attempt >= 1:
            # A list video: instead of dropping the whole video, swap out the animals whose facts
            # keep failing for other well-documented animals. The full fact-check runs again.
            log("  replacing the list items that keep failing with different animals")
            data = gemini(prompt + "\n\nYour previous draft (below) still had these accuracy "
                          "problems:\n- " + "\n- ".join(problems) + "\n\nREMOVE every list item "
                          "(animal) that any problem is about and REPLACE it with a DIFFERENT, very "
                          "well-studied animal with only textbook facts. Keep the other items exactly "
                          "as they are, keep exactly 7 items, renumber the countdown, and update the "
                          "title, thumbnail and intro if they mention a removed animal.\n\n"
                          "Previous draft:\n" + json.dumps(data))
            continue
        data = gemini(prompt + "\n\nKeep the SAME animal(s). Your previous draft had these accuracy "
                      "problems - fix exactly these (correct the claim, or remove it if unsure) and "
                      "change nothing else that is correct:\n- " + "\n- ".join(problems)
                      + "\n\nPrevious draft:\n" + json.dumps(data))
    raise FactCheckFailed(data.get("topic") or data.get("title", "?"))


class FactCheckFailed(RuntimeError):
    def __init__(self, topic):
        super().__init__(f"Topic '{topic}' did not pass the fact-check")
        self.topic = topic


def write_script(mode, history):
    """Two different animals at most; each gets up to 3 fact-checked drafts."""
    skip = []
    for _ in range(3):
        try:
            return _write_script(mode, history + skip)
        except FactCheckFailed as e:
            log(str(e), "- trying a different animal")
            skip.append(e.topic)
    raise RuntimeError("Three topics failed the fact-check - no video this time")


def fact_check(data):
    """Second, strict Gemini pass. Returns a list of serious problems (empty = OK)."""
    narration = "\n".join(s["text"] for s in data["scenes"])
    prompt = f"""You are a careful zoology fact-checker for a wildlife documentary channel.

Check this narration and title. Report a problem ONLY if you are confident it is real:
- MAJOR: a statement presented as fact that is false or invented, a wrong animal name, a wrong
  number (size, speed, venom, lifespan, distance), a wrong place/habitat, a myth presented as fact,
  or a claim mixed up between two different species.
- MINOR: anything else (slightly vague wording, simplification, rounding).
Always MAJOR: a myth or debunked claim told as true; the wrong species; anything that is "actually"
different from what the narration says.
Do not report a problem if the text already says the correct thing.
Ignore the friendly closing line (a holiday greeting such as "Merry Christmas!" or "Happy New Year!", a question to viewers, "Subscribe"): it is not a factual claim and is never a problem.

TITLE: {data.get('title', '')}
NARRATION:
{narration}

Return ONLY JSON: {{"problems": [{{"severity": "MAJOR" or "MINOR", "issue": "short description"}}]}}
(empty list if all is fine)."""
    try:
        res = gemini(prompt)
    except Exception as e:
        log("  fact-check unavailable:", e)
        return ["fact-check could not run"]
    major = []
    if isinstance(res, dict):
        items = res.get("problems", [])
    elif isinstance(res, list):          # the model sometimes returns the list directly
        items = res
    else:
        return ["fact-check answer could not be read"]
    for x in items:
        if isinstance(x, dict):
            sev, issue = str(x.get("severity", "")).upper(), str(x.get("issue", "")).strip()
        else:
            sev, issue = "MAJOR", str(x).strip()
        if not issue:
            continue
        low = issue.lower()
        # Safer rule: every note blocks the video UNLESS it is clearly only about style.
        style_only = any(w in low for w in (
            "vague", "wording", "phrasing", "simplif", "style", "spelling", "grammar",
            "could be clearer", "more precise", "nitpick", "slightly", "tone"))
        serious = not style_only or any(w in low for w in (
            "hoax", "myth", "false", "incorrect", "wrong", "inaccurate", "not true", "actually",
            "understatement", "overstatement", "exaggerat", "outdated", "not "))
        if sev.startswith("MAJOR") or serious:
            major.append(issue)
        else:
            log("  fact-check note (minor, ignored):", issue[:160])
    return major


def fake_script(mode):
    n = 6 if mode == "short" else 12
    return {
        "topic": f"test topic {random.randint(1, 9999)}",
        "title": "Test: This Frog Can Freeze Solid and Come Back to Life! #Shorts",
        "description": "Test description.\nSubscribe for more!\n#animals #facts",
        "tags": ["animal facts", "wood frog"],
        "thumb_text": "THIS FROG FREEZES SOLID",
        "thumb_prompt": "a frog",
        "scenes": [{"text": f"Scene number {i + 1}. The wood frog can freeze solid in winter "
                            f"and wake up again in spring!", "image_prompt": "a frog"}
                   for i in range(n)],
    }


# ----------------------------------------------------------------- 2. images
CF_IMAGE_OFF = False   # set to True after "daily free allocation" is used up, so we stop asking


def cloudflare_image(full, path, seed):
    """Cloudflare Workers AI (free daily allowance) - FLUX schnell."""
    global CF_IMAGE_OFF
    import base64
    if CF_IMAGE_OFF:
        return False
    for attempt in range(3):
        try:
            r = requests.post(
                f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/"
                "@cf/black-forest-labs/flux-1-schnell",
                headers={"Authorization": f"Bearer {CF_TOKEN}"},
                json={"prompt": full[:2000], "steps": 8}, timeout=120)
            data = r.json()
            if r.status_code == 200 and data.get("result", {}).get("image"):
                path.write_bytes(base64.b64decode(data["result"]["image"]))
                Image.open(path).verify()
                return True
            log(f"  cloudflare HTTP {r.status_code}: {str(data.get('errors'))[:200]}")
            if "daily free allocation" in str(data.get("errors")):
                CF_IMAGE_OFF = True
                log("  cloudflare daily limit used up - not asking again in this run")
                return False
        except Exception as e:
            log("  cloudflare error", e)
        time.sleep(5 * (attempt + 1))
    return False


GEMINI_IMAGE_OFF = False   # set to True after a "no quota" answer, so we stop asking


def gemini_image(full, path, ratio):
    """Gemini native image generation ("Nano Banana") with the GEMINI_API_KEY.
    Needs billing turned on in Google AI Studio (the free tier has no image quota)."""
    global GEMINI_IMAGE_OFF
    import base64
    if GEMINI_IMAGE_OFF:
        return False
    quota_fails = 0
    for model in GEMINI_IMAGE_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        use_cfg = True
        for attempt in range(3):
            gen_cfg = {"responseModalities": ["TEXT", "IMAGE"]}
            if use_cfg:
                gen_cfg["imageConfig"] = {"aspectRatio": ratio}
            body = {"contents": [{"parts": [{"text": f"Generate an image ({ratio}): {full}"}]}],
                    "generationConfig": gen_cfg}
            try:
                r = requests.post(url, json=body, timeout=180,
                                  headers={"x-goog-api-key": GEMINI_KEY})
                if r.status_code == 400 and use_cfg:
                    use_cfg = False             # older model: retry without imageConfig
                    continue
                if r.status_code in (400, 403, 404):
                    log(f"  gemini-image {model}: {r.status_code} {r.text[:200]}")
                    break                       # model not available -> next model
                if r.status_code == 429:
                    log(f"  gemini-image {model}: 429 quota/rate limit {r.text[:150]}")
                    if ("PerDay" in r.text or "limit: 0" in r.text
                            or "exceeded your current quota" in r.text):
                        quota_fails += 1
                        break                   # quota gone -> next model
                    time.sleep(25 * (attempt + 1))
                    continue
                if r.status_code >= 500:
                    time.sleep(10)
                    continue
                r.raise_for_status()
                parts = r.json()["candidates"][0]["content"]["parts"]
                for part in parts:
                    blob = part.get("inlineData") or part.get("inline_data")
                    if blob and blob.get("data"):
                        path.write_bytes(base64.b64decode(blob["data"]))
                        Image.open(path).verify()
                        log(f"  image by {model}")
                        return True
                log(f"  gemini-image {model}: no image in answer, retrying")
            except Exception as e:
                log(f"  gemini-image {model} error {e}")
                time.sleep(5)
    if quota_fails == len(GEMINI_IMAGE_MODELS):
        GEMINI_IMAGE_OFF = True
        log("  Gemini images: no quota on this key (turn on billing in AI Studio). "
            "Using Cloudflare for the rest of this video.")
    return False


def get_image(prompt, path, gen_w, gen_h, seed, ratio="9:16"):
    full = f"{prompt}, {IMAGE_STYLE}"
    # 1) Gemini (Nano Banana) - best quality
    if GEMINI_KEY and gemini_image(full, path, ratio):
        return True
    log("  Gemini image failed, trying backup generators")
    # 2) Cloudflare backup
    # (Cloudflare makes square images that get cropped to the video size,
    #  so keep the animal in the centre)
    cf_prompt = f"{prompt}, the animal centered in the middle of the frame, {IMAGE_STYLE}"
    if CF_ACCOUNT and CF_TOKEN and cloudflare_image(cf_prompt, path, seed):
        return True
    # 3) Pollinations only with a paid key (the free tier adds a watermark)
    q = urllib.parse.quote(full[:900])
    tries = []
    if POLLI_KEY:
        tries.append(("pollinations",
                      f"https://gen.pollinations.ai/image/{q}?model=flux&width={gen_w}"
                      f"&height={gen_h}&seed={seed}&nologo=true&key={POLLI_KEY}", 0))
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
        draw_brand(d, W, H, p)
    img.save(dst)


def draw_brand(d, W, H, p):
    bf = load_font(int(p["font"] * 0.45))
    bw = d.textlength(CHANNEL_NAME, font=bf)
    by = int(H * 0.07) if W < H else int(H * 0.05)
    d.text(((W - bw) / 2, by), CHANNEL_NAME, font=bf, fill=CAPTION_HIGHLIGHT,
           stroke_width=4, stroke_fill=(0, 0, 0))


def chunk_png(words, active, W, H, p, dst, show_brand):
    """Short TikTok-style caption: 2-4 big words in the lower part of the screen,
    the word being spoken in yellow, no dark box."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    size = p["font"]
    words = [w.upper() for w in words]
    max_w = W * 0.88
    # shrink the font if one word is too wide
    font = load_font(size)
    while size > 40 and max(d.textlength(w, font=font) for w in words) > max_w:
        size -= 4
        font = load_font(size)
    space = d.textlength(" ", font=font)
    # wrap into lines (normally 1 line, max 2)
    lines, cur = [], []
    for i, w in enumerate(words):
        test = " ".join(words[j] for j in cur + [i])
        if cur and d.textlength(test, font=font) > max_w:
            lines.append(cur)
            cur = [i]
        else:
            cur.append(i)
    if cur:
        lines.append(cur)
    lh = int(size * 1.2)
    y0 = int(H * p["cap_y"] - lh * len(lines) / 2)
    stroke = max(6, size // 9)
    for li, idxs in enumerate(lines):
        line_w = sum(d.textlength(words[i], font=font) for i in idxs) + space * (len(idxs) - 1)
        x = (W - line_w) / 2
        y = y0 + li * lh
        for i in idxs:
            colour = CAPTION_HIGHLIGHT if i == active else (255, 255, 255)
            # soft shadow, then thick black outline
            d.text((x + 5, y + 7), words[i], font=font, fill=(0, 0, 0, 150))
            d.text((x, y), words[i], font=font, fill=colour,
                   stroke_width=stroke, stroke_fill=(0, 0, 0))
            x += d.textlength(words[i], font=font) + space
    if show_brand:
        draw_brand(d, W, H, p)
    img.save(dst)


def caption_track(text, timings, total, W, H, p, prefix, show_brand):
    """Make one PNG per spoken word. Returns [(png, start, end)]."""
    words = text.split()
    if len(timings) != len(words):
        # word timings missing / do not match -> spread words over the audio
        weights = [len(w) + 2 for w in words]
        t, step, timings = 0.15, (total - 0.3) / sum(weights), []
        for wt in weights:
            timings.append((t, t + wt * step))
            t += wt * step
    n = p.get("chunk", 3)
    out = []
    for c in range(0, len(words), n):
        group = words[c:c + n]
        for k in range(len(group)):
            i = c + k
            start = 0.0 if i == 0 else timings[i][0]
            end = timings[i + 1][0] if i + 1 < len(words) else total
            png = WORK / f"{prefix}_{i:03d}.png"
            chunk_png(group, k, W, H, p, png, show_brand)
            out.append((png, start, max(end, start + 0.05)))
    return out


# ----------------------------------------------------------------- thumbnail
THUMB_FONT_URL = "https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf"


def thumb_font(size):
    """Anton = the heavy condensed font most big YouTube thumbnails use.
    Downloaded once (free Google Font); falls back to DejaVu Bold."""
    local = ROOT / "fonts" / "Anton-Regular.ttf"
    for f in [local, Path("/usr/share/fonts/truetype/google-fonts/ofl/anton/Anton-Regular.ttf")]:
        if f.exists():
            return ImageFont.truetype(str(f), size)
    if not TEST_MODE:
        try:
            r = requests.get(THUMB_FONT_URL, timeout=60)
            if r.status_code == 200 and len(r.content) > 10000:
                local.parent.mkdir(exist_ok=True)
                local.write_bytes(r.content)
                return ImageFont.truetype(str(local), size)
        except Exception as e:
            log("  font download failed", e)
    return load_font(int(size * 0.8))


def _text_layer(text, font, fill, box=None, pad=(34, 14), stroke=0, shadow=True):
    """One line of thumbnail text on its own transparent layer (optionally on a coloured box)."""
    tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    l, t, r, b = tmp.textbbox((0, 0), text, font=font, stroke_width=stroke)
    w, h = r - l, b - t
    px, py = pad if box else (stroke + 12, stroke + 12)
    layer = Image.new("RGBA", (w + px * 2 + 20, h + py * 2 + 20), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    if box:
        d.rectangle([10 + 8, 10 + 10, 10 + w + px * 2 + 8, 10 + h + py * 2 + 10], fill=(0, 0, 0, 140))
        d.rectangle([10, 10, 10 + w + px * 2, 10 + h + py * 2], fill=box)
    elif shadow:
        d.text((10 + px - l + 7, 10 + py - t + 9), text, font=font, fill=(0, 0, 0, 200),
               stroke_width=stroke, stroke_fill=(0, 0, 0, 200))
    d.text((10 + px - l, 10 + py - t), text, font=font, fill=fill,
           stroke_width=stroke, stroke_fill=(0, 0, 0))
    return layer


def _split_lines(words, max_lines=3):
    if len(words) <= 2:
        return [" ".join(words)]
    if len(words) == 3:
        return [" ".join(words[:1]), " ".join(words[1:])] if len(words[0]) > 4 \
            else [" ".join(words[:2]), words[2]]
    if len(words) == 4:
        return [" ".join(words[:2]), " ".join(words[2:])]
    return [" ".join(words[:2]), " ".join(words[2:4]), " ".join(words[4:])][:max_lines]


def _thumb_extras(img, data, W, H):
    """Long videos: a red arrow from the words to the subject, and for list videos
    ("7 Animals...", "10 Stars...") a big number badge - both raise click-through."""
    import math
    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = W * 0.555, H * 0.66, W * 0.70, H * 0.52
    ang = math.atan2(y1 - y0, x1 - x0)
    def pt(dx, dy):
        return (x0 + dx * math.cos(ang) - dy * math.sin(ang), y0 + dx * math.sin(ang) + dy * math.cos(ang))
    L = math.hypot(x1 - x0, y1 - y0)
    shaft, head = 16, 42
    poly = [pt(0, -shaft), pt(L - head, -shaft), pt(L - head, -head), pt(L, 0),
            pt(L - head, head), pt(L - head, shaft), pt(0, shaft)]
    d.polygon([(x + 5, y + 6) for x, y in poly], fill=(0, 0, 0, 150))
    d.polygon(poly, fill=(235, 30, 35, 255), outline=(255, 255, 255, 255), width=5)
    m = re.match(r"\s*(\d{1,2})\b", data.get("title", ""))
    if m:
        r, cx, cy = 74, 104, 100
        d.ellipse([cx - r + 5, cy - r + 7, cx + r + 5, cy + r + 7], fill=(0, 0, 0, 150))
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(235, 30, 35, 255), outline=(255, 255, 255, 255), width=6)
        f = thumb_font(120 if len(m.group(1)) == 1 else 96)
        d.text((cx, cy + 4), m.group(1), font=f, fill=(255, 255, 255), anchor="mm",
               stroke_width=3, stroke_fill=(0, 0, 0))


def make_thumbnail(data, mode, fallback_img, seed):
    """Professional thumbnail:
       - its own AI image, composed with empty space for the text
       - cinematic colour grade + dark gradient behind the text
       - huge Anton font, last line on a tilted yellow box (the 'punch' words)."""
    from PIL import ImageEnhance
    short = mode == "short"
    W, H = (1080, 1920) if short else (1280, 720)
    p = PROFILES[mode]
    raw = WORK / "thumb_raw.jpg"
    prompt = data.get("thumb_prompt") or data["scenes"][0]["image_prompt"]
    if short:
        prompt += (", the animal big in the LOWER two thirds of the frame, calm dark blurred "
                   "background in the top third (empty space for a title)")
    else:
        prompt += (", the animal big on the RIGHT half of the frame looking at the camera, "
                   "dark blurred empty background on the left half (space for a title)")
    prompt += (", cinematic movie poster lighting, rim light around the animal, "
               "high contrast, vivid saturated colours, razor sharp eyes")
    if TEST_MODE:
        fake_image(raw, p["gen_w"], p["gen_h"], 3)
        ok = True
    else:
        ok = False
        clip_name = (data.get("scenes") or [{}])[0].get("clip")
        if short and clip_name:   # Short cover = first frame: a REAL photo looks trustworthy
            ok = pixabay_photo(clip_name, raw, set(), vertical=True)
        if not ok:
            prompt += ", absolutely no text, no letters, no words, no numbers, no signs, no captions"
            ok = get_image(prompt, raw, p["gen_w"], p["gen_h"], seed, p["ratio"])
    base = WORK / "thumb_base.jpg"
    fit_cover(raw if ok else fallback_img, W, H, base)
    img = Image.open(base).convert("RGB")
    if not short:
        # long-video thumbnail: zoom in toward the right side so the subject is bigger
        # (subjects looked small on phones), and lift the brightness a little
        zw, zh = int(W * 0.84), int(H * 0.84)
        img = img.crop((W - zw, (H - zh) // 2, W, (H - zh) // 2 + zh)).resize((W, H), Image.LANCZOS)
        img = ImageEnhance.Brightness(img).enhance(1.08)

    # cinematic grade: punchy colour, contrast, a little warmth, sharp
    img = ImageEnhance.Color(img).enhance(1.35)
    img = ImageEnhance.Contrast(img).enhance(1.18)
    r_, g_, b_ = img.split()
    img = Image.merge("RGB", (r_.point(lambda v: min(255, int(v * 1.05))), g_,
                              b_.point(lambda v: int(v * 0.95))))
    img = img.filter(ImageFilter.UnsharpMask(radius=3, percent=90, threshold=2))

    # dark gradient where the text goes + soft vignette
    grad = Image.new("L", (W, H), 0)
    gd = ImageDraw.Draw(grad)
    if short:
        for y in range(int(H * 0.45)):
            gd.line([(0, y), (W, y)], fill=int(215 * (1 - y / (H * 0.45)) ** 1.3))
    else:
        for x in range(int(W * 0.62)):
            gd.line([(x, 0), (x, H)], fill=int(225 * (1 - x / (W * 0.62)) ** 1.2))
    img = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), img, grad)
    vig = Image.new("L", (W, H), 0)
    ImageDraw.Draw(vig).ellipse([-W * 0.2, -H * 0.12, W * 1.2, H * 1.12], fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(min(W, H) // 5))
    img = Image.composite(img, Image.new("RGB", (W, H), (0, 0, 0)), vig).convert("RGBA")

    # ---- text
    text = (data.get("thumb_text") or data["title"]).upper().replace("#SHORTS", "")
    words = re.sub(r"[^A-Z0-9'!?% ]", " ", text).split()[:6]
    lines = _split_lines(words)
    area_w = W * 0.88 if short else W * 0.56
    size = 260 if short else 150
    while True:
        font = thumb_font(size)
        widths = [ImageDraw.Draw(img).textlength(l, font=font) for l in lines]
        if max(widths) + 80 <= area_w or size <= 60:
            break
        size -= 6
    stroke = max(4, size // 22)
    layers = []
    for i, line in enumerate(lines):
        last = i == len(lines) - 1 and len(lines) > 1
        if last:   # punch line: black text on a yellow box, tilted
            lay = _text_layer(line, font, (15, 15, 15), box=CAPTION_HIGHLIGHT + (255,))
            lay = lay.rotate(3, resample=Image.BICUBIC, expand=True)
        else:
            lay = _text_layer(line, font, (255, 255, 255), stroke=stroke, shadow=False)
        layers.append(lay)
    total_h = sum(l.height for l in layers) - 18 * (len(layers) - 1)
    # Instagram grid crops the very top/bottom of covers, so keep the title inside the safe band
    y = int(H * 0.24) if short else int((H - total_h) / 2)
    for lay in layers:
        x = int((W - lay.width) / 2) if short else int(W * 0.04)
        img.alpha_composite(lay, (max(0, x), y))
        y += lay.height - 18

    if not short:
        _thumb_extras(img, data, W, H)
    out = OUT / "thumbnail.jpg"
    img.convert("RGB").save(out, quality=95)
    log("Thumbnail ready:", " / ".join(lines))
    return out


def add_hook_text(video, text, W, H):
    """Shorts: the punch words (same as the thumbnail) big at the top for the first ~2.3 s,
    so a viewer knows in the first second why to keep watching. Never blocks the video."""
    words = re.sub(r"[^A-Z0-9'!?% ]", " ", (text or "").upper().replace("#SHORTS", "")).split()[:5]
    if not words:
        return
    lines = _split_lines(words)
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    size = 150
    while True:
        font = thumb_font(size)
        widths = [ImageDraw.Draw(canvas).textlength(l, font=font) for l in lines]
        if max(widths) + 80 <= W * 0.88 or size <= 60:
            break
        size -= 6
    stroke = max(4, size // 22)
    # inside the band Instagram keeps for grid covers (it crops the top edge)
    y = int(H * 0.2)
    for i, line in enumerate(lines):
        last = i == len(lines) - 1 and len(lines) > 1
        lay = (_text_layer(line, font, (15, 15, 15), box=CAPTION_HIGHLIGHT + (255,)).rotate(
            3, resample=Image.BICUBIC, expand=True) if last
            else _text_layer(line, font, (255, 255, 255), stroke=stroke, shadow=False))
        canvas.alpha_composite(lay, (max(0, int((W - lay.width) / 2)), y))
        y += lay.height - 18
    png = WORK / "hook_text.png"
    canvas.save(png)
    tmp = Path(str(video) + ".hook.mp4")
    run(["ffmpeg", "-nostdin", "-y", "-i", str(video), "-i", str(png), "-filter_complex",
         "[0:v]format=yuv420p,setsar=1[b];[1:v]format=rgba[h];"
         "[b][h]overlay=0:0:enable='lt(t,2.6)'[v]",
         "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp)])
    os.replace(tmp, video)
    log("  hook text added:", " / ".join(lines))


def thumb_clip(thumb, dst, W, H, secs=0.6):
    """A short still clip of the thumbnail (added to the end of a Short, so you can
    pick it as the cover frame in the YouTube app)."""
    run(["ffmpeg", "-y", "-loop", "1", "-i", str(thumb), "-f", "lavfi", "-i",
         "anullsrc=channel_layout=stereo:sample_rate=44100",
         "-vf", f"scale={W}:{H},setsar=1,format=yuv420p", "-t", f"{secs}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(dst)])


# ----------------------------------------------------------------- 3. voice
async def _tts(text, path, rate):
    """Edge TTS voice + the start/end time of every spoken word."""
    import edge_tts
    try:
        com = edge_tts.Communicate(text, VOICE, rate=rate, boundary="WordBoundary")
    except TypeError:                      # older edge-tts gives word timings by default
        com = edge_tts.Communicate(text, VOICE, rate=rate)
    timings = []
    with open(path, "wb") as f:
        async for chunk in com.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                s = chunk["offset"] / 1e7
                timings.append((s, s + chunk["duration"] / 1e7))
    return timings


def make_voice(text, path, mode):
    if TEST_MODE:
        dur = max(2.0, len(text.split()) / 2.6)
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
             "-q:a", "4", str(path)])
        return []
    global VOICE
    rate = "+8%" if mode == "short" else "+3%"
    backups = [VOICE, VOICE, VOICE, "en-US-ChristopherNeural", "en-US-GuyNeural",
               "en-US-EricNeural", VOICE, "en-US-BrianNeural"]
    for attempt, voice in enumerate(backups):
        try:
            VOICE = voice
            timings = asyncio.run(_tts(text, path, rate))
            if path.exists() and path.stat().st_size > 1000:
                VOICE = backups[0]
                return timings
        except Exception as e:
            log(f"  tts error ({voice}, try {attempt + 1}/{len(backups)}):", str(e)[:120])
        time.sleep(min(15 * (attempt + 1), 60))     # Microsoft limits: wait longer each time
    VOICE = backups[0]
    raise RuntimeError("Voice generation failed")


def trim_voice(src, timings, dst):
    """Edge TTS puts ~0.7 s of silence before and after every clip, which made the narration
    stop-and-go between scenes. Cut the audio to the spoken words and shift the word timings."""
    if not timings:
        return src, timings
    start = max(0.0, timings[0][0] - 0.06)
    end = min(duration(src), timings[-1][1] + 0.18)
    run(["ffmpeg", "-y", "-i", str(src), "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
         "-c:a", "aac", "-b:a", "192k", str(dst)])
    return dst, [(a - start, b - start) for a, b in timings]


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=nw=1:nk=1", str(path)]).strip())


# ----------------------------------------------------------------- 4. video
def scene_clip(img, caps, audio, dst, W, H, idx, dur):
    """caps = [(png, start, end)] - each caption shown only while its word is spoken."""
    frames = int(dur * FPS) + 1
    zoom_in = idx % 2 == 0
    step = 0.12 / frames
    z = (f"min(1+{step:.6f}*on,1.12)" if zoom_in else f"max(1.12-{step:.6f}*on,1.0)")
    # gentle side drift for variety
    drift = ["iw/2-(iw/zoom/2)", "(iw-iw/zoom)*on/" + str(frames), "(iw-iw/zoom)*(1-on/" + str(frames) + ")"][idx % 3]
    vf = (f"[0:v]scale={W * 2}:{H * 2},zoompan=z='{z}':d={frames}:x='{drift}':"
          f"y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS},setsar=1[v0];")
    inputs = ["-i", str(img), "-i", str(audio)]
    last = "v0"
    for k, (png, s, e) in enumerate(caps):
        inputs += ["-i", str(png)]
        vf += (f"[{last}][{k + 2}:v]overlay=0:0:format=auto:"
               f"enable='between(t,{s:.3f},{e:.3f})'[v{k + 1}];")
        last = f"v{k + 1}"
    vf += f"[{last}]format=yuv420p[v];[1:a]apad=pad_dur=0.12,aresample=44100[a]"
    run(["ffmpeg", "-y", *inputs,
         "-filter_complex", vf, "-map", "[v]", "-map", "[a]",
         "-t", f"{dur:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(dst)])



STOP = {"the", "a", "an", "of", "and", "in", "on", "at", "to", "for", "with", "from", "by",
        "painting", "photo", "photograph", "map", "old", "image", "picture", "drawing", "illustration"}


def _keywords(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOP}


BAD_TAGS = {"ai", "generated", "3d", "render", "rendering", "illustration", "cartoon",
            "animation", "animated", "drawing", "clipart", "vector", "toy", "statue", "logo",
            "screen", "greenscreen", "chroma", "chromakey", "keying", "isolated", "transparent",
            "alpha", "matte", "sculpture", "figurine", "artwork", "art", "metal", "craft",
            "carving", "souvenir", "decoration", "ornament", "plush", "stuffed", "taxidermy",
            "skeleton", "fossil", "museum"}


def _is_greenscreen(path):
    """True if a frame of the clip is mostly pure chroma-key green (a green-screen clip)."""
    try:
        for t in ("1", "3"):
            raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", t, "-i", str(path),
                                  "-frames:v", "1", "-vf", "scale=48:48", "-f", "rawvideo",
                                  "-pix_fmt", "rgb24", "-"], capture_output=True, timeout=60).stdout
            n = len(raw) // 3
            if not n:
                continue
            green = sum(1 for i in range(0, n * 3, 3)
                        if raw[i + 1] > 150 and raw[i] < 110 and raw[i + 2] < 110)
            if green / n > 0.2:
                return True
    except Exception:
        return False
    return False


NAME_EXTRAS = {"common", "southern", "northern", "eastern", "western", "central", "giant", "great",
               "greater", "lesser", "little", "small", "big", "large", "dwarf", "pygmy", "wild",
               "american", "african", "asian", "european", "australian", "indian", "chinese",
               "japanese", "arctic", "antarctic", "tropical", "head", "face", "eye", "eyes", "foot",
               "feet", "claw", "claws", "tail", "close", "closeup", "baby", "adult", "male", "female"}


def _tags_match(query, tags):
    """The stock item must show the animal itself: every word of the animal name
    (e.g. 'cone' and 'snail' in 'cone snail') must be in the tags, and no AI/cartoon/toy items."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2 and w not in STOP]
    tagw = _keywords(tags)
    if tagw & BAD_TAGS:
        return False
    if not words:
        return True
    def has(w):
        return (w in tagw or (w.endswith("s") and w[:-1] in tagw) or (w + "s") in tagw
                or (w + "es") in tagw or (w.endswith("es") and w[:-2] in tagw))
    # EVERY word of the animal name must be in the tags: 'cone snail' needs 'cone' too,
    # otherwise a plain garden snail would be shown for a cone snail (wrong animal).
    # Place/size words and body parts ('southern', 'giant', 'head') are not needed: stock
    # photos of a southern cassowary are simply tagged 'cassowary'.
    need = [w for w in words if w not in NAME_EXTRAS] or words[-1:]
    return all(has(w) for w in need)


# ----------------------------------------------------------------- real video clips (Pixabay)
def pixabay_video(query, dst, avoid, min_secs=4):
    """A real stock video clip (free Pixabay licence) whose tags match the search words.
    Returns (path, width, height) or None."""
    if not (PIXABAY_KEY and query):
        return None
    try:
        r = requests.get("https://pixabay.com/api/videos/", timeout=40, params={
            "key": PIXABAY_KEY, "q": query[:100], "safesearch": "true", "per_page": 20,
            "order": "popular"})
        hits = r.json().get("hits", [])
    except Exception as e:
        log("  pixabay video error", e)
        return None
    want = _keywords(query)
    for h in hits:
        vid_id = h.get("id")
        if vid_id in avoid or h.get("duration", 0) < min_secs:
            continue
        if not _tags_match(query, h.get("tags", "")):
            continue
        vids = h.get("videos", {})
        pick = None
        for size in ("large", "medium"):
            v = vids.get(size) or {}
            if v.get("url") and v.get("width", 0) >= 1280 and v.get("size", 0) < 60_000_000:
                pick = v
                break
        if not pick:
            continue
        try:
            data = requests.get(pick["url"], timeout=120).content
            if len(data) < 100_000:
                continue
            dst.write_bytes(data)
            w, h_ = pick["width"], pick["height"]
        except Exception:
            continue
        avoid.add(vid_id)
        if _is_greenscreen(dst):
            log(f"  skipped green-screen clip for '{query}'")
            continue
        log(f"  video clip for '{query}': {h.get('tags', '')[:60]}")
        return dst, w, h_
    return None


def pixabay_photo_count(query):
    """How many good real Pixabay photos show this animal (0 when no key / error)."""
    if not (PIXABAY_KEY and query):
        return 99           # cannot check - do not block the topic
    try:
        r = requests.get("https://pixabay.com/api/", timeout=40, params={
            "key": PIXABAY_KEY, "q": query[:100], "image_type": "photo", "safesearch": "true",
            "per_page": 50, "min_width": 1280, "min_height": 1280})
        hits = r.json().get("hits", [])
    except Exception:
        return 99
    return sum(1 for h in hits if _tags_match(query, h.get("tags", "")))


def _without_photos(data, mode):
    """Short: the main animal needs at least 3 real photos, else the video would need AI
    pictures, and when the AI quota is out the whole run fails. Returns the name or None."""
    if mode != "short" or not isinstance(data, dict):
        return None
    scenes = [s for s in data.get("scenes", []) if isinstance(s, dict)]
    name = (scenes[0].get("clip") if scenes else "") or ""
    if not name:
        return None
    n = pixabay_photo_count(name)
    log(f"  real photos available for '{name}': {n}")
    return name if n < 3 else None


def pixabay_photo(query, dst, avoid, vertical=True):
    """A real stock photo (free Pixabay licence) whose tags match the animal name.
    Used when the AI picture services are out of quota."""
    if not (PIXABAY_KEY and query):
        return False
    want = _keywords(query)
    for orient in (("vertical", "all") if vertical else ("horizontal", "all")):
        try:
            r = requests.get("https://pixabay.com/api/", timeout=40, params={
                "key": PIXABAY_KEY, "q": query[:100], "image_type": "photo",
                "safesearch": "true", "per_page": 40, "orientation": orient,
                "min_width": 1280, "min_height": 1280, "order": "popular"})
            hits = r.json().get("hits", [])
        except Exception as e:
            log("  pixabay photo error", e)
            return False
        for h in hits:
            pid = h.get("id")
            if pid in avoid:
                continue
            if not _tags_match(query, h.get("tags", "")):
                continue
            url = h.get("fullHDURL") or h.get("imageURL") or h.get("largeImageURL")
            if not url or min(h.get("imageWidth", 0), h.get("imageHeight", 0)) < 1280:
                continue
            try:
                data = requests.get(url, timeout=60).content
                dst.write_bytes(data)
                Image.open(dst).verify()
                if min(Image.open(dst).size) < 720:      # HD only: skip small pictures
                    continue
            except Exception:
                continue
            avoid.add(pid)
            log(f"  real photo for '{query}': {h.get('tags', '')[:60]}")
            return True
    return False


def video_scene_clip(video, vw, vh, caps, audio, dst, W, H, dur):
    """Scene with a moving clip. Wide clips in a vertical video are shown big, full width,
    over a blurred copy of themselves (nothing important is cut off)."""
    if H > W and vw > vh:
        vf = (f"[0:v]fps={FPS},split=2[a][b];"
              f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
              f"boxblur=20:2,eq=brightness=-0.12[bg];"
              f"[b]scale={W}:-2,setsar=1[fg];"
              f"[bg][fg]overlay=x=(W-w)/2:y=H*0.40-h/2,setsar=1[v0];")
    else:
        vf = (f"[0:v]fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,"
              f"crop={W}:{H},setsar=1[v0];")
    inputs = ["-stream_loop", "-1", "-i", str(video), "-i", str(audio)]
    last = "v0"
    for k, (png, s, e) in enumerate(caps):
        inputs += ["-i", str(png)]
        vf += (f"[{last}][{k + 2}:v]overlay=0:0:format=auto:"
               f"enable='between(t,{s:.3f},{e:.3f})'[v{k + 1}];")
        last = f"v{k + 1}"
    vf += f"[{last}]format=yuv420p[v];[1:a]apad=pad_dur=0.12,aresample=44100[a]"
    run(["ffmpeg", "-y", *inputs,
         "-filter_complex", vf, "-map", "[v]", "-map", "[a]",
         "-t", f"{dur:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(dst)])


# ----------------------------------------------------------------- background music
# 4 chords x 3 notes (Hz); tempo = arpeggio steps per second
MUSIC_MOODS = {
  "mystery": dict(ch=[[220.0,261.63,329.63],[174.61,220.0,261.63],[196.0,246.94,293.66],[164.81,207.65,246.94]], step=4, seg=4.0, kick=1.0),
  "space":   dict(ch=[[293.66,440.0,587.33],[233.08,349.23,466.16],[349.23,523.25,698.46],[261.63,392.0,523.25]], step=3, seg=5.0, kick=2.0),
  "nature":  dict(ch=[[261.63,329.63,392.0],[196.0,246.94,293.66],[220.0,261.63,329.63],[174.61,220.0,261.63]], step=5, seg=3.2, kick=0.6),
}
def _chord_note(ch, i, seg):
    e = str(ch[3][i])
    for k in (2, 1, 0):
        e = f"if(eq(mod(floor(t/{seg}),4),{k}),{ch[k][i]},{e})"
    return e
def _music_expr(m):
    ch, step, seg, kick = m["ch"], m["step"], m["seg"], m["kick"]
    n = [_chord_note(ch, i, seg) for i in range(3)]
    # arpeggio: up-down pattern 0 1 2 1, plucked
    idx = f"mod(floor(t*{step}),4)"
    arp_f = f"if(eq({idx},0),{n[0]},if(eq({idx},2),{n[2]},{n[1]}))*2"
    arp = f"0.30*exp(-7*mod(t,1/{step}))*(sin(2*PI*({arp_f})*t)+0.3*sin(4*PI*({arp_f})*t))"
    pad = "0.10*(" + "+".join(f"sin(2*PI*({x})*t)+0.33*sin(6*PI*({x})*t)" for x in n) + ")"
    bass = f"0.28*sin(2*PI*({n[0]})/4*t)*(0.6+0.4*(1-exp(-4*mod(t,{kick}))))"
    kk = f"0.55*sin(2*PI*(45+90*exp(-30*mod(t,{kick})))*mod(t,{kick}))*exp(-9*mod(t,{kick}))"
    return f"{arp}+{pad}+{bass}+{kk}"
def make_music(dur, out, mood):
    """Copyright-free background music made right here: soft beat, bass, pad and a plucked
    arpeggio over 4 chords (different mood per channel)."""
    e = _music_expr(MUSIC_MOODS[mood])
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc='{e}':s=44100:d={dur}",
                    "-af", f"aecho=0.8:0.6:90|180:0.25|0.15,highpass=f=35,lowpass=f=6000,"
                           f"afade=t=in:d=1.5,afade=t=out:st={max(0, dur - 2.5)}:d=2.5,loudnorm=I=-18:TP=-2",
                    "-ac", "2", "-ar", "44100", out], check=True)


MUSIC_MOOD = os.getenv("MUSIC_MOOD", "nature")


def add_music(joined, final):
    """Own music file (music.mp3) if present, else generated music; music ducks under the voice."""
    music = MUSIC_FILE
    if not MUSIC_FILE.exists():
        music = WORK / "music.wav"
        try:
            make_music(round(duration(joined) + 0.5, 2), str(music), MUSIC_MOOD)
        except Exception as e:
            log("music could not be made, video without music:", e)
            run(["ffmpeg", "-y", "-i", str(joined), "-c", "copy", "-movflags", "+faststart", str(final)])
            return
    log("Adding background music")
    run(["ffmpeg", "-y", "-i", str(joined), "-stream_loop", "-1", "-i", str(music),
         "-filter_complex",
         "[1:a]volume=0.55,aresample=44100[m];[0:a]asplit=2[v][vs];"
         "[m][vs]sidechaincompress=threshold=0.03:ratio=4:attack=40:release=600[md];"
         "[v][md]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]",
         "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", str(final)])



def _subscribe_line(data):
    """Videos go to YouTube, so the closing line must say 'subscribe', not 'follow'."""
    subs = [(r"\bfollow us\b", "subscribe"), (r"\bfollow the channel\b", "subscribe to the channel"),
            (r"\bfollow (?=for|along|now)", "subscribe ")]
    for sc in data.get("scenes", []) if isinstance(data, dict) else []:
        if isinstance(sc, dict) and isinstance(sc.get("text"), str):
            t = sc["text"]
            for a, b in subs:
                t = re.sub(a, lambda m, b=b: b[0].upper() + b[1:] if m.group(0)[0] == "F" else b,
                           t, flags=re.I)
            sc["text"] = t
    return data


def build(mode):
    if not TEST_MODE:
        try:                                   # read-only: log early if the Instagram token stopped working
            from gate import ig_token_check
            ig_token_check()
        except Exception as e:
            log("IG token check skipped:", e)
    p = PROFILES[mode]
    W, H = p["W"], p["H"]
    for d in (OUT, WORK):
        d.mkdir(exist_ok=True)
        for f in d.iterdir():
            f.unlink()

    history = load_history()
    log("Writing script with Gemini...")
    data = fake_script(mode) if TEST_MODE else write_script(mode, history)
    data = _subscribe_line(data)
    log("Topic:", data.get("topic"), "| scenes:", len(data["scenes"]))

    base_seed = random.randint(1, 10_000_000)
    n = len(data["scenes"])
    images = [None] * n
    moving = [None] * n
    used_clips = set()
    used_photos = set()
    real_pool = []
    reuse_count = 0
    if not TEST_MODE and PIXABAY_KEY:
        for i, sc in enumerate(data["scenes"]):
            if i % 2 == 1 and sc.get("clip"):         # every 2nd scene: real footage of the animal
                moving[i] = pixabay_video(sc["clip"], WORK / f"vid{i:03d}.mp4", used_clips)
    for i, sc in enumerate(data["scenes"]):
        if moving[i]:
            continue
        log(f"Picture {i + 1}/{n}")
        raw, img = WORK / f"raw{i:03d}.jpg", WORK / f"img{i:03d}.jpg"
        if TEST_MODE:
            fake_image(raw, p["gen_w"], p["gen_h"], i)
            ok = True
        else:
            ok = False
            if sc.get("clip"):   # a REAL photo of the right animal beats an AI guess (AI often
                ok = pixabay_photo(sc["clip"], raw, used_photos, vertical=p["H"] > p["W"])
                if ok and i == 0:  # draws rare species wrong); AI only when no photo is left
                    log("  opening picture: real photo of the animal")
                if ok:
                    keep = WORK / f"real{i:03d}.jpg"
                    shutil.copyfile(raw, keep)
                    real_pool.append(keep)
                elif real_pool and len(real_pool) >= 2 and reuse_count < len(real_pool):
                    # no NEW photo left: reuse each real one at most once more (mirrored);
                    # with only 1 photo the whole video would show the same picture
                    src = real_pool[reuse_count % len(real_pool)]
                    reuse_count += 1
                    try:
                        Image.open(src).convert("RGB").transpose(
                            Image.FLIP_LEFT_RIGHT).save(raw, quality=95)
                        ok = True
                        log(f"  reused real photo {src.name} (no new photo; better than AI)")
                    except Exception as e:
                        log("  reuse failed:", e)
            if not ok:
                ok = get_image(sc["image_prompt"], raw, p["gen_w"], p["gen_h"], base_seed + i,
                               p["ratio"])
            if not ok:   # AI pictures out of quota: use a real photo of the animal instead
                q = sc.get("clip") or data.get("topic", "")
                ok = pixabay_photo(q, raw, used_photos, vertical=p["H"] > p["W"])
                if not ok and data.get("topic") and q != data.get("topic"):
                    ok = pixabay_photo(data["topic"], raw, used_photos, vertical=p["H"] > p["W"])
            if not ok and not any(images):
                log("  no picture yet - waiting 60 s and trying once more")
                time.sleep(60)
                ok = get_image(sc["image_prompt"], raw, p["gen_w"], p["gen_h"],
                               base_seed + i + 500, p["ratio"])
        if ok:
            try:
                fit_cover(raw, W, H, img)
                images[i] = img
            except Exception as e:
                log("  picture file broken:", e)
    good = [k for k in range(n) if images[k]]
    if not good:
        raise RuntimeError("No picture could be made for any scene (all image services failed)")
    for i in range(n):
        if not images[i] and not moving[i]:
            near = min(good, key=lambda k: (abs(k - i), k))
            log(f"  scene {i + 1}: picture failed, reusing the picture of scene {near + 1}")
            images[i] = images[near]

    clips = []
    for i, sc in enumerate(data["scenes"]):
        log(f"Scene {i + 1}/{n}")
        img = images[i]
        aud = WORK / f"voice{i:03d}.mp3"
        timings = make_voice(sc["text"], aud, mode)
        aud, timings = trim_voice(aud, timings, WORK / f"voicet{i:03d}.m4a")   # no long pauses
        dur = duration(aud) + 0.12
        caps = caption_track(sc["text"], timings, dur, W, H, p, f"cap{i:03d}",
                             show_brand=(mode == "short" or i == 0))
        clip = WORK / f"clip{i:03d}.mp4"
        done = False
        if moving[i]:
            try:
                video_scene_clip(moving[i][0], moving[i][1], moving[i][2], caps, aud, clip, W, H, dur)
                done = True
            except Exception as e:      # a broken clip must not stop the video
                log("  video clip failed, using a picture:", e)
        if not done:
            if img is None:
                img = images[min(good, key=lambda k: (abs(k - i), k))]
            scene_clip(img, caps, aud, clip, W, H, i, dur)
        clips.append(clip)

    log("Making thumbnail...")
    try:
        thumb = make_thumbnail(data, mode, images[0], base_seed + 999)
    except Exception as e:
        log("  thumbnail failed, the video continues without it:", e)
        thumb = None
    # The thumbnail design is also the first frame of the Short, so the cover YouTube shows is
    # the designed one even when the channel cannot upload custom thumbnails (not phone-verified).
    if thumb and mode == "short" and os.getenv("THUMB_IN_VIDEO", "false").lower() == "true":
        try:
            tclip = WORK / "clip_thumb.mp4"
            thumb_clip(thumb, tclip, W, H, secs=0.5)
            clips.insert(0, tclip)
        except Exception as e:
            log("  thumbnail frame not added:", e)

    lst = WORK / "list.txt"
    lst.write_text("".join(f"file '{c.name}'\n" for c in clips))
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])

    final = OUT / "video.mp4"
    add_music(joined, final)
    if mode == "short" and os.getenv("HOOK_TEXT", "true").lower() == "true":
        try:
            add_hook_text(final, data.get("thumb_text") or "", W, H)
        except Exception as e:
            log("  hook text skipped:", e)

    if mode == "short":           # Google Web Story from the same pictures (never blocks the video)
        try:
            import web_story
            web_story.save_story_assets(data, WORK, OUT)
            url = web_story.story_url(OUT, ROOT / "docs")
            if url:
                data["description"] = (data.get("description", "").strip()
                                       + f"\n\n📖 Read the picture story: {url}")
        except Exception as e:
            log("  web story assets skipped:", e)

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
    _t = re.sub(r"\s*#\w+", "", meta.get("title", "")).strip()
    if _t and _t != meta["topic"]:
        history.append(_t)      # the title too, so the repeat check also sees its wording
    save_history(history)
    log(f"DONE: {final} ({meta['seconds']} s)")


# ----------------------------------------------------------------- 5. telegram
def tg_try(what, send, tries=4, wait=5):
    """Call send() (one Telegram request) with retries.
    A short network drop (e.g. 'Connection reset by peer') must not fail the whole run.
    Returns the last response, or None if every try had a network error."""
    r = None
    for i in range(1, tries + 1):
        try:
            r = send()
            if r.status_code == 200:
                return r
            log(f"Telegram {what}: {r.status_code} {r.text[:200]} (try {i}/{tries})")
            if r.status_code < 500 and r.status_code != 429:
                return r                # bad token / chat id: retrying will not help
        except requests.RequestException as e:
            log(f"Telegram {what}: network error {e!r} (try {i}/{tries})")
        if i < tries:
            time.sleep(min(wait * i, 60))
    return r


def notify(link):
    if not (TG_TOKEN and TG_CHAT):
        log("Telegram not set up, skipping")
        return
    meta = json.loads((OUT / "meta.json").read_text())
    api = f"https://api.telegram.org/bot{TG_TOKEN}"
    kind = "🎬 New SHORT" if meta["mode"] == "short" else "🎥 New LONG video"
    video = OUT / "video.mp4"
    if video.stat().st_size < 49 * 1024 * 1024:
        def send_video():
            with open(video, "rb") as f:
                return requests.post(f"{api}/sendVideo", timeout=600,
                                     data={"chat_id": TG_CHAT, "caption": f"{kind} ({meta['seconds']} s)",
                                           "supports_streaming": "true"},
                                     files={"video": f})
        r = tg_try("video", send_video, tries=6, wait=10)
        if r is None:
            sys.exit("Telegram failed: network error on every try (video not sent)")
        log("Telegram video:", r.status_code, r.text[:200])
        if r.status_code != 200:
            sys.exit(f"Telegram failed: {r.status_code} {r.text[:200]} "
                     "(check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets)")
    else:
        log("Video is bigger than 49 MB, Telegram bot cannot send it; sending the link only")
    # the video is already delivered, so a failed text message only gives a warning
    def say(m):
        tg_try("message", lambda: requests.post(
            f"{api}/sendMessage", timeout=60,
            data={"chat_id": TG_CHAT, "text": m[:4000], "disable_web_page_preview": "true"}))

    # each piece as its own message so it is easy to copy on the phone
    for m in [f"{kind}\nDownload (HD): {link}" if link else
              f"{kind}\n(GitHub Release could not be saved this time - use the video above)",
              "TITLE 👇", meta["title"],
              "DESCRIPTION 👇", meta["description"],
              "TAGS 👇", ", ".join(meta["tags"])]:
        say(m)

    # thumbnail: Short = 1080x1920 (9:16), Long = 1280x720 (16:9)
    thumb = OUT / "thumbnail.jpg"
    if thumb.exists():
        size = "1080x1920 (Short)" if meta["mode"] == "short" else "1280x720 (Long)"
        say("THUMBNAIL 👇")
        def send_photo():
            with open(thumb, "rb") as f:
                return requests.post(f"{api}/sendPhoto",
                                     data={"chat_id": TG_CHAT, "caption": f"Thumbnail {size}"},
                                     files={"photo": f}, timeout=120)
        tg_try("thumbnail", send_photo)
        name = "thumbnail_short.jpg" if meta["mode"] == "short" else "thumbnail_long.jpg"

        def send_doc():   # full quality file, for uploading to YouTube
            with open(thumb, "rb") as f:
                return requests.post(f"{api}/sendDocument",
                                     data={"chat_id": TG_CHAT,
                                           "caption": "Full quality - YouTube par yahi file upload kijiye"},
                                     files={"document": (name, f, "image/jpeg")}, timeout=120)
        tg_try("thumbnail file", send_doc)


# ----------------------------------------------------------------- 6. youtube (optional)
SHOP_URL = "https://rokadmilan1996.github.io/wildfact-auto/"


def with_shop_link(description, title=""):
    """Add the channel's recommended-products page (Amazon Associates) to the YouTube description.
    Long videos: link on the FIRST lines (visible without "more"; links in long-video descriptions
    are clickable). Shorts: at the end, as before."""
    if SHOP_URL in description:
        return description
    link = "🛒 Animal books & gear we love: " + SHOP_URL + "\n(As an Amazon Associate I earn from qualifying purchases.)"
    if "#shorts" not in title.lower():
        description = (link + "\n\n" + description.strip())
    else:
        description = (description.rstrip() + "\n\n" + link)
    # owner 22 Dec 2026: our own kids' ebook link always on the very first line
    return (EBOOK_LINE + "\n\n" + description)[:4990]


EBOOK_URL = "https://payhip.com/b/ocFaE"
EBOOK_LINE = "📘 NEW: 50 Amazing Animals - printable kids activity book: " + EBOOK_URL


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
    body = {"snippet": {"title": meta["title"], "description": with_shop_link(meta["description"], meta["title"]),
                        "tags": meta["tags"][:30], "categoryId": "15"},  # 15 = Pets & Animals
            "status": {"privacyStatus": os.getenv("YT_PRIVACY", "public"),
                       "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True}}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(OUT / "video.mp4"), resumable=True,
                                                        chunksize=8 * 1024 * 1024))
    resp = None
    while resp is None:
        _, resp = req.next_chunk(num_retries=8)   # retries network drops / 5xx by itself
    vid = resp["id"]
    log("Uploaded: https://youtu.be/" + vid)
    try:                          # publish the Web Story only after the video is safely up
        import web_story
        web_story.publish_story(OUT, ROOT / "docs", vid)
    except Exception as e:
        log("  web story skipped:", e)
    thumb = OUT / "thumbnail.jpg"
    if thumb.exists():
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumb))).execute()
        except Exception as e:
            log("thumbnail not set (verify phone number on channel):", e)
    if meta.get("mode") == "short":
        here = Path(__file__).resolve().parent
        if (here / "IG_PAUSED").exists():
            log("Instagram posting paused by owner (IG_PAUSED file) - skipped")
        else:
            instagram_post(OUT / "video.mp4", meta)
        if (here / "FB_PAUSED").exists():
            log("Facebook Page posting paused by owner (FB_PAUSED file) - skipped")
        else:
            facebook_reel(OUT / "video.mp4", meta)


# ----------------------------------------------------------------- 6b. Instagram Reels
IG_GRAPH = "https://graph.facebook.com/v27.0"


def instagram_caption(meta, fb=False):
    """Instagram-style caption: hook, short text, hashtags (max 30), AI note."""
    title = re.sub(r"#\w+", "", meta.get("title", "")).strip()
    desc = re.sub(r"#\w+", "", meta.get("description", "")).strip()
    desc = re.sub(r"(?i)[^.!?]*subscribe[^.!?]*[.!?]?", "", desc).strip()
    tags = ["animalfacts", "wildlife", "animals", "nature", "didyouknow", "reels"]
    for t in meta.get("tags", []):
        t = re.sub(r"[^a-z0-9]", "", t.lower())
        if t and t not in tags:
            tags.append(t)
    tags = tags[:20]
    parts = [title, desc,
             ("📘 Kids activity book - 50 Amazing Animals: " + EBOOK_URL if fb
              else "📘 Kids activity book - 50 Amazing Animals: link in bio"),
             ("Follow WildFact Official" if fb else "Follow @wildfact.official")
             + " for a new animal fact every day 🐾",
             "Made with AI tools (script, voice, some pictures).",
             " ".join("#" + t for t in tags)]
    return "\n\n".join(p for p in parts if p)[:2100]


def _wf_page(token):
    """Return (page_id, page_token, ig_user_id) for the WildFact Page. Works with a User token
    (Page token is looked up via /me/accounts) and with a Page token."""
    acc = requests.get(f"{IG_GRAPH}/me/accounts", timeout=60, params={
        "fields": "id,name,access_token,instagram_business_account", "access_token": token}).json()
    pages = acc.get("data") or []
    if pages:                                            # User token
        pages.sort(key=lambda p: "wildfact" not in p.get("name", "").lower())
        for pg in pages:
            if pg.get("instagram_business_account") and pg.get("access_token"):
                return pg["id"], pg["access_token"], pg["instagram_business_account"]["id"]
        for pg in pages:
            if "wildfact" in pg.get("name", "").lower() and pg.get("access_token"):
                return pg["id"], pg["access_token"], None
    me = requests.get(f"{IG_GRAPH}/me", timeout=60, params={      # Page token
        "fields": "id,name,instagram_business_account", "access_token": token}).json()
    if "error" in me:
        err = (acc.get("error") or me["error"]).get("message")
        raise RuntimeError("token problem: " + str(err))
    return me["id"], token, (me.get("instagram_business_account") or {}).get("id")


def instagram_post(video, meta):
    """Publish the finished Short as an Instagram Reel (Instagram API with Facebook Login).
    Needs IG_PAGE_TOKEN = Page access token of the Facebook Page that is linked to the
    Instagram professional account. Never raises: Instagram problems must not stop YouTube."""
    token = os.getenv("IG_PAGE_TOKEN", "").strip()
    if not token:
        log("Instagram: IG_PAGE_TOKEN not set, skipping")
        return None
    try:
        user_token = token
        _, token, ig = _wf_page(token)
        if not ig:
            log("Instagram: no Instagram account linked to the WildFact Page")
            return None
        size = video.stat().st_size
        up, cid = {}, None
        for attempt in range(2):                   # a fresh container + upload once more if Instagram says no
            r = requests.post(f"{IG_GRAPH}/{ig}/media", timeout=60, data={
                "media_type": "REELS", "upload_type": "resumable", "caption": instagram_caption(meta),
                "share_to_feed": "true", "is_ai_generated": "true", "access_token": token}).json()
            cid = r.get("id")
            if not cid:
                log("Instagram: could not create post:", str(r)[:300])
                return None
            # 1st try: the Page token; 2nd try: the person's own token (Meta's docs use the app user's token here)
            up_token = token if attempt == 0 else user_token
            with open(video, "rb") as f:
                up = requests.post(f"https://rupload.facebook.com/ig-api-upload/v27.0/{cid}",
                                   headers={"Authorization": f"OAuth {up_token}", "offset": "0",
                                            "file_size": str(size)}, data=f, timeout=600).json()
            if up.get("success"):
                break
            st = requests.get(f"{IG_GRAPH}/{cid}", timeout=60, params={
                "fields": "status_code,status", "access_token": token}).json()
            log(f"Instagram: video upload failed (try {attempt + 1}, {size // 1024} KB):", str(up)[:300], "| status:", str(st)[:200])
            time.sleep(30)
        if not up.get("success"):
            return None
        for _ in range(60):                       # wait up to ~10 min for Instagram to process
            time.sleep(10)
            st = requests.get(f"{IG_GRAPH}/{cid}", timeout=60, params={
                "fields": "status_code,status", "access_token": token}).json()
            code = st.get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                log("Instagram: processing failed:", str(st)[:300])
                return None
        else:
            log("Instagram: still processing after 10 min, giving up this time")
            return None
        for attempt in range(3):
            pub = requests.post(f"{IG_GRAPH}/{ig}/media_publish", timeout=60, data={
                "creation_id": cid, "access_token": token}).json()
            if pub.get("id"):
                link = requests.get(f"{IG_GRAPH}/{pub['id']}", timeout=60, params={
                    "fields": "permalink", "access_token": token}).json().get("permalink", "")
                log("Instagram posted:", link or pub["id"])
                return pub["id"]
            log("Instagram: publish try failed:", str(pub)[:300])
            time.sleep(20)
    except Exception as e:
        log("Instagram error:", e)
    return None


def facebook_reel(video, meta):
    """Publish the finished Short as a Reel on the WildFact Official Facebook Page
    (same IG_PAGE_TOKEN; needs pages_manage_posts). Never raises."""
    token = os.getenv("IG_PAGE_TOKEN", "").strip()
    if not token:
        return None
    try:
        pid, token, _ = _wf_page(token)
        start = requests.post(f"{IG_GRAPH}/{pid}/video_reels", timeout=60, data={
            "upload_phase": "start", "access_token": token}).json()
        vid = start.get("video_id")
        if not vid:
            log("Facebook: could not start upload:", str(start)[:300])
            return None
        with open(video, "rb") as f:
            up = requests.post(f"https://rupload.facebook.com/video-upload/v27.0/{vid}", timeout=600,
                               headers={"Authorization": f"OAuth {token}", "offset": "0",
                                        "file_size": str(video.stat().st_size),
                                        "Content-Type": "application/octet-stream"}, data=f).json()
        if not up.get("success"):
            log("Facebook: video upload failed:", str(up)[:300])
            return None
        fin = requests.post(f"{IG_GRAPH}/{pid}/video_reels", timeout=120, data={
            "access_token": token, "video_id": vid, "upload_phase": "finish",
            "video_state": "PUBLISHED", "description": instagram_caption(meta, fb=True)}).json()
        if "error" in fin or not fin.get("success", True):
            log("Facebook: publish failed:", str(fin)[:300])
            return None
        log("Facebook Reel posted: https://www.facebook.com/reel/" + str(vid))
        return vid
    except Exception as e:
        log("Facebook error:", e)
    return None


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
    _t = re.sub(r"\s*#\w+", "", meta.get("title", "")).strip()
    if _t and _t != meta["topic"]:
        history.append(_t)      # the title too, so the repeat check also sees its wording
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
        tg_try("message", lambda: requests.post(
            f"{api}/sendMessage", timeout=60,
            data={"chat_id": TG_CHAT, "text": m[:4000], "disable_web_page_preview": "true"}))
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
    elif cmd == "igcheck":              # read-only: is the Instagram token OK? (posts nothing)
        tok = os.getenv("IG_PAGE_TOKEN", "").strip()
        r = requests.get(f"{IG_GRAPH}/me", timeout=60, params={
            "fields": "id,name,instagram_business_account{id,username}", "access_token": tok}).json()
        print("IG check:", r.get("name"), r.get("instagram_business_account"), r.get("error", ""))
    elif cmd == "instagram":            # post the finished Short to Instagram only
        instagram_post(OUT / "video.mp4", json.loads((OUT / "meta.json").read_text()))
    else:
        sys.exit(__doc__)
