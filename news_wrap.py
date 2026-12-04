"""
The NWCA Wrap — RSS -> Claude script -> TTS audio -> R2 -> podcast feed (Spotify).

Usage:
  python news_wrap.py build     # fetch articles, write script, generate audio into ./output
  python news_wrap.py publish   # upload audio to R2 and regenerate the podcast feed
  python news_wrap.py all       # build + publish in one go
  python news_wrap.py trailer assets/trailer.mp3   # one-time: add the show trailer to the feed
  python news_wrap.py collect   # save new site articles to data/articles.json (run hourly)
  python news_wrap.py review    # upload a preview and write the run's review page
  python news_wrap.py notify [--failed]   # email the preview (or a failure note)
"""
import json
import os
import re
import secrets
import subprocess
import sys
import html
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.sax.saxutils import escape

import boto3
import feedparser
import requests
from anthropic import Anthropic

# ---------- Config (all via environment variables / GitHub secrets) ----------
SITE_RSS_URL = os.environ["SITE_RSS_URL"]            # e.g. https://nwcaonline.com/rss
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

TTS_PROVIDER = os.getenv("TTS_PROVIDER", "elevenlabs")  # "elevenlabs", "openai" or "kokoro"
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "")
OPENAI_VOICE = os.getenv("OPENAI_VOICE", "onyx")
KOKORO_VOICE = os.getenv("KOKORO_VOICE") or "am_michael"  # free, runs locally; see kokoro VOICES.md

R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "")
R2_BUCKET = os.getenv("R2_BUCKET", "")
R2_PUBLIC_BASE = os.getenv("R2_PUBLIC_BASE", "").rstrip("/")  # e.g. https://podcast.nwcaonline.com
R2_PREFIX = os.getenv("R2_PREFIX", "news-wrap").strip("/")

PODCAST = {
    "title": os.getenv("PODCAST_TITLE", "The NWCA Wrap"),
    "author": os.getenv("PODCAST_AUTHOR", "National Wrestling Coaches Association"),
    "email": os.getenv("PODCAST_EMAIL", ""),
    "description": os.getenv(
        "PODCAST_DESCRIPTION",
        "The NWCA Wrap is your weekly rundown of everything happening across the National Wrestling Coaches Association. Every Friday, catch up on the week's top stories, rankings, awards, and announcements from the NWCA, all in under 10 minutes.",
    ),
    "site": os.getenv("PODCAST_SITE", "https://nwcaonline.com"),
    "cover": os.getenv("PODCAST_COVER_URL", ""),  # 3000x3000 JPG/PNG, required by Spotify/Apple
    "category": os.getenv("PODCAST_CATEGORY", "Sports"),
    "subcategory": os.getenv("PODCAST_SUBCATEGORY", "Wrestling"),
}

INTRO_MP3 = Path("assets/intro.mp3")   # optional music bumpers
OUTRO_MP3 = Path("assets/outro.mp3")
OUT = Path("output")
PRONUNCIATIONS = Path("pronunciations.json")  # see apply_pronunciations


# ---------- 1. Fetch the week's articles ----------
LOCAL_TZ = ZoneInfo(os.getenv("LOCAL_TZ", "America/Chicago"))
CUTOFF_HOUR = int(os.getenv("CUTOFF_HOUR", "14"))  # Friday cutoff, local time (matches the 2pm CT run)
# nwcaonline.com stamps pubDates with Eastern wall-clock time but always labels them "EST",
# even during daylight time, so ignore the label and read the clock time in this zone.
SITE_TZ = ZoneInfo(os.getenv("SITE_TZ", "America/New_York"))


def published_at(entry):
    raw = entry.get("published") or entry.get("updated")
    t = parsedate(raw) if raw else None  # drops the (wrong) zone label
    if t:
        return datetime(*t[:6], tzinfo=SITE_TZ)
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    return datetime(*t[:6], tzinfo=timezone.utc) if t else None


def friday_window(now=None):
    """Return (start, end) covering last Friday CUTOFF_HOUR -> this Friday CUTOFF_HOUR, local time.
    'This Friday' is the most recent Friday cutoff at or before now, so manual runs midweek
    re-cover the last completed Friday-to-Friday week. No gaps, no overlaps between episodes."""
    now = (now or datetime.now(timezone.utc)).astimezone(LOCAL_TZ)
    days_since_fri = (now.weekday() - 4) % 7  # Monday=0 ... Friday=4
    end = (now - timedelta(days=days_since_fri)).replace(
        hour=CUTOFF_HOUR, minute=0, second=0, microsecond=0)
    if end > now:  # it's Friday but before the cutoff hour
        end -= timedelta(days=7)
    start = end - timedelta(days=7)
    if os.getenv("WINDOW_END_NOW"):  # one-off catch-up run: also take articles posted after the cutoff
        end = now
    return start, end


def published_links():
    """Article links already used in a published episode, so a catch-up run's extra
    articles aren't repeated the following week."""
    if not R2_PUBLIC_BASE:
        return set()
    try:
        r = requests.get(f"{R2_PUBLIC_BASE}/{R2_PREFIX}/episodes.json", timeout=30)
        if r.status_code == 404:
            return set()
        r.raise_for_status()
        return {l["link"] for ep in r.json() for l in ep.get("links", [])}
    except (requests.RequestException, ValueError) as err:
        print(f"WARNING: couldn't read published episodes ({err}); repeats won't be skipped.")
        return set()


# The site's feed only carries its 10 newest items, so a busy week can push early stories out
# before Friday. An hourly `collect` run saves every article it sees here (committed to the repo),
# and the build reads these saved articles alongside the live feed.
SAVED_ARTICLES = Path("data/articles.json")
KEEP_DAYS = 35


# The site files division stories (NJCAA, NAIA, NCWA, ...) under their own sections, which
# don't appear in the "general" feed, so read every section's feed. Override with
# SITE_RSS_SECTIONS="general d1men ..." if the site adds or renames sections.
FEED_SECTIONS = os.getenv("SITE_RSS_SECTIONS", "general d1men d2men d3men ncaaw naiam naiaw "
                          "njcaam njcaaw ncwam ncwaw cccaam cccaaw").split()
FULL_TEXT_DAYS = 10      # fetch full article text for stories this recent
FULL_TEXT_CHARS = 12000  # ranking stories carry long tables


def feed_urls():
    parts = urlsplit(SITE_RSS_URL)
    query = dict(parse_qsl(parts.query))
    if "path" not in query:
        return [SITE_RSS_URL]
    return [urlunsplit(parts._replace(query=urlencode({**query, "path": section})))
            for section in FEED_SECTIONS]


def feed_articles():
    """Every section feed's items (summaries only; see add_full_text), one per link."""
    articles = {}
    for url in feed_urls():
        feed = feedparser.parse(url)
        if feed.get("bozo") and not feed.entries:
            print(f"WARNING: couldn't read feed {url}: {feed.get('bozo_exception')}")
        for e in feed.entries:
            published = published_at(e)
            if not published or not e.get("link") or e["link"] in articles:
                continue
            body = e.content[0].value if e.get("content") else e.get("summary", "")
            body = re.sub(r"<[^>]+>", " ", body)
            body = re.sub(r"\s+", " ", body).strip()[:FULL_TEXT_CHARS]
            articles[e["link"]] = {"title": e.get("title", ""), "link": e["link"],
                                   "published": published.isoformat(), "body": body}
    return list(articles.values())


def full_text(link):
    """The whole story from the article's print-friendly page (the feeds carry only a summary)."""
    url = f"{link}{'&' if '?' in link else '?'}print=true"
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0 (NWCA Wrap podcast)"})
    r.raise_for_status()
    t = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", r.text)
    t = re.sub(r"(?i)<br\s*/?>|</p>|</tr>|</h\d>|</li>|</div>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in t.splitlines()]
    lines = [line for line in lines if line and not line.startswith("Copyright ©")
             and line not in ("National Wrestling Coaches Association", "Print Friendly Version")]
    return "\n".join(lines)[:FULL_TEXT_CHARS]


def add_full_text(articles):
    """Swap each recent article's feed summary for its full text, once (marked "full")."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=FULL_TEXT_DAYS)
    for a in articles:
        if a.get("full") or datetime.fromisoformat(a["published"]) < cutoff:
            continue
        try:
            text = full_text(a["link"])
        except requests.RequestException as err:
            print(f"WARNING: couldn't fetch full text of {a['title']} ({err}); using the summary.")
            continue
        if len(text) > len(a["body"]):
            a["body"], a["full"] = text, True
            print(f"Full text ({len(text)} chars): {a['title']}")


def load_saved():
    return json.loads(SAVED_ARTICLES.read_text()) if SAVED_ARTICLES.exists() else []


def collect():
    """Save any new feed articles to SAVED_ARTICLES, dropping ones older than KEEP_DAYS."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    recent = lambda a: datetime.fromisoformat(a["published"]) >= cutoff  # also skips old pinned posts
    saved = {a["link"]: a for a in load_saved() if recent(a)}
    new = [a for a in feed_articles() if a["link"] not in saved and recent(a)]
    for a in new:
        saved[a["link"]] = a
        print(f"Saved: {a['title']}")
    add_full_text(saved.values())
    kept = sorted(saved.values(), key=lambda a: a["published"], reverse=True)
    SAVED_ARTICLES.parent.mkdir(exist_ok=True)
    SAVED_ARTICLES.write_text(json.dumps(kept, indent=2, ensure_ascii=False) + "\n")
    print(f"{len(new)} new; {len(kept)} saved articles.")


def fetch_articles():
    start, end = friday_window()
    print(f"Window: {start:%a %b %d %I:%M%p} -> {end:%a %b %d %I:%M%p} {LOCAL_TZ.key}")
    already_aired = published_links()
    # Manual runs can leave out articles: SKIP_ARTICLES="phrase one; phrase two" matches titles or links.
    skip_terms = [t.strip() for t in os.getenv("SKIP_ARTICLES", "").split(";") if t.strip()]
    pool = {a["link"]: a for a in load_saved()}
    for a in feed_articles():  # live feed wins for anything edited, but keep saved full text
        saved = pool.get(a["link"])
        pool[a["link"]] = saved if saved and saved.get("full") and saved["title"] == a["title"] else a
    articles = []
    for a in sorted(pool.values(), key=lambda a: a["published"], reverse=True):
        published = datetime.fromisoformat(a["published"])
        if not (start <= published < end):
            continue
        if a["link"] in already_aired:
            print(f"Skipping (already aired): {a['title']}")
            continue
        if any(term.lower() in f'{a["title"]} {a["link"]}'.lower() for term in skip_terms):
            print(f"Skipping (left out for this run): {a['title']}")
            continue
        articles.append(a)
    add_full_text(articles)
    return [{"title": a["title"], "link": a["link"],
             "date": datetime.fromisoformat(a["published"]).strftime("%B %d"), "body": a["body"]}
            for a in articles]


# ---------- 2. Write the episode script with Claude ----------
SYSTEM_PROMPT = """You write the script for The NWCA Wrap, a short weekly audio podcast
from the National Wrestling Coaches Association. Write ONLY the words the host speaks:
no stage directions, no headings, no markdown, no URLs, no emoji.
- Warm, energetic, conversational broadcaster tone; 5 to 8 minutes spoken (about 750-1100 words).
- Open by naming the show ("This is The NWCA Wrap") with a quick welcome and the date range; close with a sign-off pointing listeners to nwcaonline.com.
- Cover every article, biggest news first, with natural transitions.
- Stick strictly to facts in the articles. Never invent results, quotes, or numbers.
- Write numbers and abbreviations the way they should be spoken (e.g. "Division One", "N-C-A-A")."""


def ask_claude(system, content, max_tokens):
    """Return Claude's full reply. Hidden reasoning counts toward max_tokens, so a reply can stop
    early; retry once with double the room, and fail rather than voice a cut-off script."""
    for limit in (max_tokens, max_tokens * 2):
        msg = Anthropic().messages.create(model=CLAUDE_MODEL, max_tokens=limit, system=system,
                                          messages=[{"role": "user", "content": content}])
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        if msg.stop_reason == "end_turn" and text:
            return text
        print(f"Warning: Claude's reply stopped early ({msg.stop_reason}, {msg.usage.output_tokens} tokens)")
    raise RuntimeError("Claude's reply was incomplete twice")


def write_script(articles):
    start, end = friday_window()
    week_label = f"{start:%B %d} through {end:%B %d, %Y}"
    payload = "\n\n".join(
        f"ARTICLE {i+1}: {a['title']} ({a['date']})\n{a['body']}" for i, a in enumerate(articles)
    )
    note = os.getenv("EDITOR_NOTE", "").strip()  # one-off instruction from a manual run
    note = f"Editor's note for this episode (follow it): {note}\n\n" if note else ""
    script = ask_claude(SYSTEM_PROMPT, f"This episode covers {week_label}.\n\n{note}{payload}", 8000)

    # Second short call for episode title + show notes
    raw = ask_claude("Return ONLY JSON: {\"title\": str (under 70 chars), \"summary\": str (2-3 sentences)}. No markdown.",
                     script, 2000)
    info = json.loads(re.sub(r"```(json)?", "", raw).strip())
    return script, info


# Social post for the episode. The Spotify episode link only exists after Spotify picks the
# episode up, so the post leaves a placeholder to paste it into.
LINK_PLACEHOLDER = "[SPOTIFY LINK]"
SOCIAL_PROMPT = f"""You write the social media post announcing this week's episode of The NWCA Wrap,
the weekly podcast of the National Wrestling Coaches Association, from the episode script.
Return two versions, exactly in this layout and nothing else:

FACEBOOK / INSTAGRAM / LINKEDIN
<a bold-style hook line starting with 🎙️ that names The NWCA Wrap and the week's theme>
<blank line, then one short line per story, each starting with a fitting emoji and a bold label>
<a closing line like "Four minutes on the week in college wrestling. 🎧", using the real length>
{LINK_PLACEHOLDER}
<5-6 hashtags, always including #NWCAWrap and #CollegeWrestling>

X
<one sentence under 230 characters covering the top stories, starting with 🎙️, then 🎧 {LINK_PLACEHOLDER} #NWCAWrap #CollegeWrestling>

Rules: use only facts from the script, never invent anything. Write abbreviations normally
(NCAA, NAIA, NCWA, NWCA, Division I) rather than the spoken spellings in the script.
Use {LINK_PLACEHOLDER} exactly as written wherever the episode link goes; never write a URL."""


def write_social(script, minutes):
    post = ask_claude(SOCIAL_PROMPT, f"Episode length: about {minutes} minutes.\n\n{script}", 4000)
    return post if LINK_PLACEHOLDER in post else f"{post}\n\n{LINK_PLACEHOLDER}"


DIGIT_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def term_pattern(term):
    """Regex for a pronunciations.json key. An acronym like NJCAA or 3C2A also matches the spelled-out
    forms the script uses ("N-J-C-A-A", "Three-C-Two-A"); any other key matches as a whole word."""
    if re.fullmatch(r"[A-Z0-9]{2,}", term):
        parts = [rf"(?:{c}|{DIGIT_WORDS[int(c)]})" if c.isdigit() else c for c in term]
        return re.compile(r"(?<![\w\[-])" + r"[-. ]?".join(parts) + r"(?![\w\]-])", re.IGNORECASE)
    return re.compile(rf"(?<![\w\[-]){re.escape(term)}(?![\w\]-])")  # [..] = already marked up


def kokoro_phonemes(word, ipa):
    """Kokoro's inline markup: speak `word` with exactly these phonemes."""
    return f"[{word}](/{ipa}/)"


# "live" as in a live broadcast (rhymes with five), not "where they live" (rhymes with give).
# The voice guesses from grammar and often gets "watch it live on Flo" wrong, so these say it outright.
LIVE_ADJ_IPA = "lˈIv"
LIVE_BEFORE = (r"watch|watches|watched|watching|stream|streams|streamed|streaming|air|airs|aired|airing|"
               r"broadcast|broadcasts|broadcasting|televised|carried|shown|go|goes|going|went|is|are|was|"
               r"were|be|been|being|catch|follow|tune in|available")
LIVE_AFTER = (r"stream|streams|streaming|streamed|coverage|results?|scoring|scores?|updates?|broadcasts?|"
              r"look|action|events?|audio|video|blog|feed|shows?|brackets?|webcast|television|TV|"
              r"pay-per-view|PPV|from|tonight|today|this weekend|online")
LIVE_RULES = [
    # watch it live, airs live, will be live, go live, catch all the action live ...
    re.compile(rf"(\b(?:{LIVE_BEFORE})(?:\s+(?:it|them|every match|all|all the action|the action))?\s+)(live)\b",
               re.IGNORECASE),
    # live coverage, live results, live-streamed, live from, live at 7 ...
    re.compile(rf"(?<!\[)\b(live)(?=[\s-]+(?:{LIVE_AFTER})\b|\s+at\s+\d)", re.IGNORECASE),
    # live on FloWrestling / ESPN ... (but not "live on campus")
    re.compile(r"(?<!\[)\b(live)(?=\s+on\s+(?:Flo|ESPN|BTN|Big Ten Network|NBC|Peacock|Fox|FS1|YouTube|Facebook|"
               r"TrackWrestling|Trackwrestling|the N-?W-?C-?A|N-W-C-A|NWCA|nwcaonline))", re.IGNORECASE),
]


def mark_live(text):
    text = re.sub(r"\b(live)(-?stream(?:s|ed|ing)?)\b",
                  lambda m: kokoro_phonemes(m.group(0), LIVE_ADJ_IPA + "stɹˌim" +
                                            {"s": "z", "ed": "d", "ing": "ɪŋ"}.get(
                                                re.sub(r"^-?stream", "", m.group(2).lower()), "")),
                  text, flags=re.IGNORECASE)
    first, second, third = LIVE_RULES
    text = first.sub(lambda m: m.group(1) + kokoro_phonemes(m.group(2), LIVE_ADJ_IPA), text)
    for rule in (second, third):
        text = rule.sub(lambda m: kokoro_phonemes(m.group(1), LIVE_ADJ_IPA), text)
    return text


def apply_pronunciations(text, kokoro=None, guide=None):
    """pronunciations.json maps a word to either a respelling ("Naasz": "Nahz") or
    {"say": respelling, "ipa": Kokoro phonemes, "kokoro": text for Kokoro}. Kokoro gets its own
    text where given (it can carry phoneme markup and pauses), else the exact phonemes; other
    voices get the respelling."""
    kokoro = TTS_PROVIDER == "kokoro" if kokoro is None else kokoro
    if PRONUNCIATIONS.exists():
        for word, spoken in json.loads(PRONUNCIATIONS.read_text()).items():
            if isinstance(spoken, str):
                spoken = {"say": spoken}
            if kokoro and spoken.get("kokoro"):
                text = term_pattern(word).sub(lambda m: spoken["kokoro"], text)
            elif kokoro and spoken.get("ipa"):
                text = term_pattern(word).sub(lambda m: kokoro_phonemes(m.group(0), spoken["ipa"]), text)
            elif spoken.get("say"):
                text = term_pattern(word).sub(lambda m: spoken["say"], text)
    if kokoro:
        for word, entry in (guide or {}).items():  # this week's name guide (see name_guide)
            text = term_pattern(word).sub(lambda m: kokoro_phonemes(m.group(0), entry["ipa"]), text)
        text = mark_live(text)
    return text


# ---------- Name guide ----------
# Kokoro's dictionary lacks many names (Shvartsman, Clackamas, even Ethan), and its fallback
# guesses them by spelling rules. Before voicing, Claude gives the usual US pronunciation of each
# unknown word in Kokoro's phoneme notation. pronunciations.json still wins for anything it lists.
NAME_GUIDE_PROMPT = """You are a pronunciation guide for an American sports podcast about college wrestling.
For each word, give how a knowledgeable American sportscaster would say it, using the sentence for
context (a person's first or last name, a school, a town). Use the most common US pronunciation of
the name; for a school or place, the local one.

Return ONLY a JSON object, no markdown: {"Word": {"say": "KAY-lib", "ipa": "kˈAlɪb", "sure": true}, ...}
- "say": a plain respelling with the stressed syllable in capitals.
- "ipa": Kokoro phoneme notation, which is American IPA with these rules:
  diphthongs are single capital letters: A as in day, I as in my, O as in go, W as in now, Y as in boy;
  ʤ as in jam, ʧ as in chin, ɹ for r, ɡ for g, ᵊ for a weak schwa before l or n (bottle = bˈɑɾᵊl);
  put ˈ (main stress) or ˌ (secondary stress) DIRECTLY BEFORE THE STRESSED VOWEL, not before the syllable;
  no spaces, dots, slashes or length marks.
  Examples: Caleb kˈAlɪb, Lehigh lˈihˌI, Mercyhurst mˈɜɹsihˌɜɹst, Theraworx θˈɛɹəwˌɜɹks,
  Shvartsman ʃvˈɑɹtsmən, Ducato dukˈɑɾO, Umpqua ˈʌmpkwɑ, Naasz nˈɑz.
- "sure": false if the name is rare or you are guessing between pronunciations.
Include every word given, spelled exactly as given."""

IPA_FIXES = [("d͡ʒ", "ʤ"), ("t͡ʃ", "ʧ"), ("dʒ", "ʤ"), ("tʃ", "ʧ"), ("eɪ", "A"), ("aɪ", "I"),
             ("oʊ", "O"), ("əʊ", "O"), ("aʊ", "W"), ("ɔɪ", "Y"), ("ɚ", "əɹ"), ("ɝ", "ɜɹ"), ("r", "ɹ"),
             ("g", "ɡ"), ("ɫ", "l"), ("ɒ", "ɑ"), ("e", "A"), ("o", "O"), ("a", "ɑ"), ("y", "j"),
             ("ː", ""), ("ˑ", ""), (".", ""), ("/", ""), (" ", "")]
KOKORO_VOWELS = set("AIOWYæɑɔəɛɜɪʊʌiuᵊᵻ")


def kokoro_ipa(ipa):
    """Coerce common IPA habits into Kokoro's notation and move each stress mark to just before
    its vowel. Returns None if anything outside Kokoro's American symbol set is left."""
    from misaki.en import US_VOCAB
    for a, b in IPA_FIXES:
        ipa = ipa.replace(a, b)
    out, pending = [], ""
    for ch in ipa:
        if ch in "ˈˌ":
            pending = ch
        elif ch in KOKORO_VOWELS and pending:
            out += [pending, ch]
            pending = ""
        else:
            out.append(ch)
    ipa = "".join(out)
    return ipa if ipa and set(ipa) <= US_VOCAB and set(ipa) & KOKORO_VOWELS else None


def unknown_words(script):
    """Capitalized words Kokoro's dictionary doesn't know, with a sentence each for context."""
    from misaki import en
    g2p = en.G2P(trf=False, british=False, fallback=None)
    listed = ({k.lower().rstrip(".") for k in json.loads(PRONUNCIATIONS.read_text())}
              if PRONUNCIATIONS.exists() else set())
    found = {}
    for sentence in re.split(r"(?<=[.!?])\s+", script):
        for word in re.findall(r"(?<![\w-])[A-Z][a-z]+(?:[A-Z][a-z]+)*(?![\w-])", sentence):
            if word in found or word.lower() in listed:
                continue
            if "❓" in g2p(word)[0]:
                found[word] = sentence.strip()
    return found


def name_guide(script):
    """{word: {"say", "ipa", "sure"}} for this script's unknown words; {} if anything goes wrong."""
    try:
        words = unknown_words(script)
        if not words:
            return {}
        listing = "\n".join(f"{w}: {s}" for w, s in words.items())
        raw = ask_claude(NAME_GUIDE_PROMPT, listing, 8000)
        reply = json.loads(re.sub(r"```(json)?", "", raw).strip())
        guide = {}
        for word, entry in reply.items():
            ipa = kokoro_ipa(str(entry.get("ipa", ""))) if isinstance(entry, dict) else None
            if word in words and ipa:
                guide[word] = {"say": str(entry.get("say", "")), "ipa": ipa, "sure": entry.get("sure") is not False}
            elif word in words:
                print(f"Name guide: no usable phonemes for {word} ({entry}); the voice will guess.")
        print(f"Name guide: {len(guide)} of {len(words)} unknown words")
        return guide
    except Exception as err:  # never hold up the episode over the name guide
        print(f"WARNING: name guide failed ({err}); the voice will guess unknown names.")
        return {}


# ---------- 3. Text-to-speech ----------
def chunk_text(text, limit):
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks, cur = [], ""
    for s in sentences:
        if len(cur) + len(s) + 1 > limit and cur:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


_kokoro = None


def kokoro_chunk(text, path):
    global _kokoro
    import numpy as np
    import soundfile as sf
    if _kokoro is None:
        from kokoro import KPipeline
        _kokoro = KPipeline(lang_code="a")  # American English
    audio = np.concatenate([a for _, _, a in _kokoro(text, voice=KOKORO_VOICE)])
    wav = Path(path).with_suffix(".wav")
    sf.write(wav, audio, 24000)
    subprocess.run(["ffmpeg", "-y", "-i", str(wav), "-ar", "44100", "-ac", "2", "-b:a", "128k", str(path)],
                   check=True, capture_output=True)
    wav.unlink()


def tts_chunk(text, path):
    if TTS_PROVIDER == "kokoro":
        kokoro_chunk(text, path)
        return
    if TTS_PROVIDER == "elevenlabs":
        r = requests.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}",
            headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]},
            json={"text": text, "model_id": "eleven_multilingual_v2"},
            timeout=300,
        )
    else:
        r = requests.post(
            "https://api.openai.com/v1/audio/speech",
            headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
            json={"model": "gpt-4o-mini-tts", "voice": OPENAI_VOICE, "input": text},
            timeout=300,
        )
    r.raise_for_status()
    Path(path).write_bytes(r.content)


def synthesize(script, out_mp3, guide=None):
    limit = 4500 if TTS_PROVIDER == "elevenlabs" else 4000
    tmp = Path(tempfile.mkdtemp())
    parts = []
    if INTRO_MP3.exists():
        parts.append(INTRO_MP3.resolve())
    for i, c in enumerate(chunk_text(apply_pronunciations(script, guide=guide), limit)):
        p = tmp / f"part{i:03d}.mp3"
        tts_chunk(c, p)
        parts.append(p)
    if OUTRO_MP3.exists():
        parts.append(OUTRO_MP3.resolve())
    listfile = tmp / "list.txt"
    listfile.write_text("".join(f"file '{p}'\n" for p in parts))
    # Re-encode so intro/voice/outro with different bitrates join cleanly
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
                    "-ar", "44100", "-ac", "2", "-b:a", "128k", str(out_mp3)],
                   check=True, capture_output=True)


def duration_seconds(mp3):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(mp3)],
                         capture_output=True, text=True, check=True).stdout
    return int(float(out.strip()))


# ---------- Build stage ----------
def build():
    OUT.mkdir(exist_ok=True)
    articles = fetch_articles()
    if not articles:
        print("No new articles this week — skipping episode.")
        (OUT / "SKIP").write_text("no articles")
        return
    print(f"Found {len(articles)} articles.")
    script, info = write_script(articles)
    (OUT / "script.txt").write_text(script)

    guide = name_guide(script) if TTS_PROVIDER == "kokoro" else {}
    (OUT / "names.json").write_text(json.dumps(guide, indent=2, ensure_ascii=False))

    slug = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    mp3 = OUT / f"{slug}.mp3"
    synthesize(script, mp3, guide)

    episode = {
        "slug": slug,
        "title": info["title"],
        "summary": info["summary"],
        "links": [{"title": a["title"], "link": a["link"]} for a in articles],
        "pub_date": format_datetime(datetime.now(timezone.utc)),
        "duration": duration_seconds(mp3),
        "bytes": mp3.stat().st_size,
        "file": mp3.name,
    }
    (OUT / "episode.json").write_text(json.dumps(episode, indent=2))
    print(f"Built episode: {episode['title']} ({episode['duration']}s)")

    try:  # a failed post shouldn't hold up the episode
        (OUT / "social.txt").write_text(write_social(script, round(episode["duration"] / 60)))
    except Exception as e:
        print(f"Warning: couldn't write the social post: {e}")


# ---------- 4. Publish stage: R2 + podcast feed ----------
def r2():
    return boto3.client(
        "s3",
        endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )


def build_feed(episodes):
    feed_url = f"{R2_PUBLIC_BASE}/{R2_PREFIX}/feed.xml"
    p = {k: escape(v) for k, v in PODCAST.items()}
    items = []
    for ep in sorted(episodes, key=lambda e: e["slug"], reverse=True):
        url = f"{R2_PUBLIC_BASE}/{R2_PREFIX}/episodes/{ep['file']}"
        notes = escape(ep["summary"]) + "&lt;br/&gt;&lt;br/&gt;Stories this week:&lt;br/&gt;" + "".join(
            f"&lt;a href=\"{escape(l['link'])}\"&gt;{escape(l['title'])}&lt;/a&gt;&lt;br/&gt;"
            for l in ep["links"])
        items.append(f"""    <item>
      <title>{escape(ep['title'])}</title>
      <description>{notes}</description>
      <itunes:summary>{escape(ep['summary'])}</itunes:summary>
      <enclosure url="{url}" length="{ep['bytes']}" type="audio/mpeg"/>
      <guid isPermaLink="false">nwca-news-wrap-{ep['slug']}</guid>
      <pubDate>{ep['pub_date']}</pubDate>
      <itunes:duration>{ep['duration']}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
      <itunes:episodeType>{ep.get('type', 'full')}</itunes:episodeType>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{p['title']}</title>
    <link>{p['site']}</link>
    <language>en-us</language>
    <description>{p['description']}</description>
    <atom:link href="{feed_url}" rel="self" type="application/rss+xml"/>
    <itunes:author>{p['author']}</itunes:author>
    <itunes:owner><itunes:name>{p['author']}</itunes:name><itunes:email>{p['email']}</itunes:email></itunes:owner>
    <itunes:image href="{p['cover']}"/>
    <itunes:category text="{p['category']}"><itunes:category text="{p['subcategory']}"/></itunes:category>
    <itunes:explicit>false</itunes:explicit>
    <itunes:type>episodic</itunes:type>
{chr(10).join(items)}
  </channel>
</rss>
"""


PREVIEW_PREFIX = f"{R2_PREFIX}/previews"  # not in the feed; cleared when an episode publishes


def review():
    """Upload a preview of the built episode to an unlisted R2 address and write the run's
    review page (title, listen link, stories, social post, script), so it can be checked
    and approved from a phone without downloading anything."""
    lines = []
    if (OUT / "SKIP").exists():
        lines += ["## No episode this week", "No new articles were posted, so there's nothing to approve."]
    else:
        ep = json.loads((OUT / "episode.json").read_text())
        key = f"{PREVIEW_PREFIX}/{ep['slug']}-{secrets.token_hex(8)}.mp3"
        r2().upload_file(str(OUT / ep["file"]), R2_BUCKET, key, ExtraArgs={"ContentType": "audio/mpeg"})
        (OUT / "preview_url.txt").write_text(f"{R2_PUBLIC_BASE}/{key}")
        minutes, seconds = divmod(ep["duration"], 60)
        lines += [f"## {ep['title']}",
                  f"### [▶️ Listen to the preview ({minutes}:{seconds:02d})]({R2_PUBLIC_BASE}/{key})",
                  "This preview isn't in the podcast feed. When it sounds right, click **Review deployments** "
                  "above, check **podcast**, then **Approve and deploy**.", "",
                  ep["summary"], "", "**Stories**"]
        lines += [f"- [{l['title']}]({l['link']})" for l in ep["links"]]
        if (OUT / "social.txt").exists():
            lines += ["", "## Social media post",
                      f"Paste the Spotify episode link where it says **{LINK_PLACEHOLDER}** once Spotify publishes the episode.",
                      "", "```", (OUT / "social.txt").read_text(), "```"]
        else:
            lines += ["", "_The social media post couldn't be written this week; see the build log._"]
        names = names_to_check()
        if names:
            lines += ["", "## Names the voice was taught this week",
                      "Hear one that's wrong? Add it to `pronunciations.json` (or ask Claude to); that always wins.", ""]
            lines += [f"- {'❓ ' if not n['sure'] else ''}**{w}**: {n['say']}" for w, n in names]
        lines += ["", "<details><summary><b>Script</b></summary>", "",
                  (OUT / "script.txt").read_text(), "", "</details>"]
    page = "\n".join(lines) + "\n"
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(page)
    else:
        print(page)


def run_url():
    return f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/{os.getenv('GITHUB_REPOSITORY', '')}/actions/runs/{os.getenv('GITHUB_RUN_ID', '')}"


def names_to_check():
    """This week's name guide, least certain first, as [(word, entry)]."""
    path = OUT / "names.json"
    names = json.loads(path.read_text()) if path.exists() else {}
    return sorted(names.items(), key=lambda kv: (kv[1]["sure"], kv[0].lower()))


def preview_email(failed=False):
    """(subject, text, html) for the Friday email: the preview link, how to approve,
    the stories, the social post and the script; or a short note on quiet or failed weeks."""
    h = lambda t: escape(t, {'"': "&quot;"})
    button = lambda url, label, color: (
        f'<a href="{h(url)}" style="display:inline-block;padding:12px 20px;margin:4px 8px 4px 0;background:{color};'
        f'color:#fff;text-decoration:none;border-radius:6px;font-weight:bold">{label}</a>')
    if failed:
        text = f"Friday's build didn't finish, so there's no preview yet. Open the run to see what went wrong:\n{run_url()}"
        return ("⚠️ The NWCA Wrap: this week's build failed", text,
                f"<p>Friday's build didn't finish, so there's no preview yet.</p>{button(run_url(), 'Open the run', '#b42318')}")
    if (OUT / "SKIP").exists():
        text = "No new articles were posted on nwcaonline.com this week, so there's no episode and nothing to approve."
        return ("The NWCA Wrap: no episode this week", text, f"<p>{text}</p>")

    ep = json.loads((OUT / "episode.json").read_text())
    listen = (OUT / "preview_url.txt").read_text().strip()
    script = (OUT / "script.txt").read_text().strip()
    social = (OUT / "social.txt").read_text().strip() if (OUT / "social.txt").exists() else ""
    length = "%d:%02d" % divmod(ep["duration"], 60)
    approve = "On the run page, click Review deployments, check podcast, then Approve and deploy (signed in to GitHub as natenaasz)."
    paste = f"Paste the Spotify episode link where it says {LINK_PLACEHOLDER} once Spotify publishes the episode."
    names = names_to_check()
    fix_names = "Hear one that's wrong? Ask Claude to add it to pronunciations.json; that always wins."

    text = "\n".join([
        ep["title"], "", f"Listen to the preview ({length}): {listen}", f"Approve or reject: {run_url()}", approve, "",
        ep["summary"], "", "STORIES", *[f"- {l['title']}: {l['link']}" for l in ep["links"]], "",
        "SOCIAL MEDIA POST", paste, "", social or "(The social post couldn't be written this week; see the run log.)", "",
        *(["NAMES THE VOICE WAS TAUGHT (? = not sure)", fix_names,
           *[f"- {'? ' if not n['sure'] else ''}{w}: {n['say']}" for w, n in names], ""] if names else []),
        "SCRIPT", "", script])
    html = "".join([
        '<div style="font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.5;color:#1f2328;max-width:640px">',
        f'<h2 style="margin:0 0 12px">{h(ep["title"])}</h2>',
        button(listen, f"▶ Listen to the preview ({length})", "#1f6feb"), button(run_url(), "Approve or reject", "#1a7f37"),
        f'<p style="color:#59636e;font-size:13px">{h(approve)}</p>',
        f"<p>{h(ep['summary'])}</p>",
        "<h3>Stories</h3><ul>", *[f'<li><a href="{h(l["link"])}">{h(l["title"])}</a></li>' for l in ep["links"]], "</ul>",
        "<h3>Social media post</h3>", f'<p style="color:#59636e;font-size:13px">{h(paste)}</p>',
        f'<pre style="white-space:pre-wrap;font-family:inherit;background:#f6f8fa;padding:12px;border-radius:6px">{h(social)}</pre>'
        if social else "<p><i>The social post couldn't be written this week; see the run log.</i></p>",
        *(["<h3>Names the voice was taught</h3>", f'<p style="color:#59636e;font-size:13px">{h(fix_names)} ❓ = not sure.</p><ul>',
           *[f"<li>{'❓ ' if not n['sure'] else ''}<b>{h(w)}</b>: {h(n['say'])}</li>" for w, n in names], "</ul>"]
          if names else []),
        "<h3>Script</h3>", *[f"<p>{h(p)}</p>" for p in script.split("\n\n")], "</div>"])
    return f"🎙️ Ready to review: {ep['title']}", text, html


def notify(failed=False):
    """Email the preview (or a quiet-week / failure note) through the nwca-wrap-trigger Worker."""
    url, secret = os.getenv("NOTIFY_URL"), os.getenv("NOTIFY_SECRET")
    if not (url and secret):
        print("NOTIFY_URL / NOTIFY_SECRET not set; skipping the email.")
        return
    subject, text, html = preview_email(failed)
    r = requests.post(url, json={"subject": subject, "text": text, "html": html},
                      headers={"Authorization": f"Bearer {secret}"}, timeout=60)
    r.raise_for_status()
    print(f"Emailed: {subject}")


def publish():
    if (OUT / "SKIP").exists():
        print("Nothing to publish.")
        return
    ep = json.loads((OUT / "episode.json").read_text())
    s3 = r2()
    s3.upload_file(str(OUT / ep["file"]), R2_BUCKET, f"{R2_PREFIX}/episodes/{ep['file']}",
                   ExtraArgs={"ContentType": "audio/mpeg"})

    index_key = f"{R2_PREFIX}/episodes.json"
    try:
        episodes = json.loads(s3.get_object(Bucket=R2_BUCKET, Key=index_key)["Body"].read())
    except s3.exceptions.NoSuchKey:
        episodes = []
    episodes = [e for e in episodes if e["slug"] != ep["slug"]] + [ep]

    s3.put_object(Bucket=R2_BUCKET, Key=index_key, Body=json.dumps(episodes, indent=2),
                  ContentType="application/json")
    s3.put_object(Bucket=R2_BUCKET, Key=f"{R2_PREFIX}/feed.xml", Body=build_feed(episodes),
                  ContentType="application/rss+xml", CacheControl="max-age=300")
    previews = s3.list_objects_v2(Bucket=R2_BUCKET, Prefix=f"{PREVIEW_PREFIX}/").get("Contents", [])
    for obj in previews:
        s3.delete_object(Bucket=R2_BUCKET, Key=obj["Key"])
    print(f"Published. Feed: {R2_PUBLIC_BASE}/{R2_PREFIX}/feed.xml")


def publish_trailer(mp3_path):
    """One-time: add the show trailer to the feed (Spotify pins it as the show's preview)."""
    import shutil
    OUT.mkdir(exist_ok=True)
    dst = OUT / "trailer.mp3"
    shutil.copy(mp3_path, dst)
    ep = {
        "slug": "0000-trailer",
        "type": "trailer",
        "title": "Introducing The NWCA Wrap",
        "summary": ("All of the NWCA's weekly news, in one spot. The NWCA Wrap is a quick weekly recap of the "
                    "top stories, rankings, awards, and announcements from the National Wrestling Coaches "
                    "Association. New episodes drop every Friday afternoon. Follow now so you never miss a week, "
                    "and find full stories at nwcaonline.com."),
        "links": [],
        "pub_date": format_datetime(datetime.now(timezone.utc)),
        "duration": duration_seconds(dst),
        "bytes": dst.stat().st_size,
        "file": dst.name,
    }
    (OUT / "episode.json").write_text(json.dumps(ep, indent=2))
    (OUT / "SKIP").unlink(missing_ok=True)
    publish()


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "trailer":
        publish_trailer(sys.argv[2])
        sys.exit()
    if len(sys.argv) > 1 and sys.argv[1] in ("collect", "review", "notify"):
        if sys.argv[1] == "notify":
            notify(failed="--failed" in sys.argv)
        else:
            {"collect": collect, "review": review}[sys.argv[1]]()
        sys.exit()
    stage = sys.argv[1] if len(sys.argv) > 1 else "all"
    if stage in ("build", "all"):
        build()
    if stage in ("publish", "all"):
        publish()
