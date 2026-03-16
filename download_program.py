#!/usr/bin/env python3
"""
ABC Listen - Program Episode Downloader

Searches for programs via Algolia, fetches episode data from Terminus GraphQL API,
and downloads audio files.
"""

from datetime import datetime, timezone, timedelta
import json
import os
import re
import subprocess
import urllib.request
import urllib.parse

# Australian Central Daylight Time (UTC+10:30) for SA broadcasts
ACDT = timezone(timedelta(hours=10, minutes=30))

# --- Algolia Config (from decompiled app) ---
ALGOLIA_APP_ID = "Y63Q32NVDL"
ALGOLIA_API_KEY = "1308ee32babf86e3ef28d8590f49618e"
ALGOLIA_INDEX = "ABC_production_listenapp"

# --- Terminus GraphQL ---
TERMINUS_URL = "https://api.abc.net.au/terminus/graphql/query"


def algolia_search(query, hits_per_page=10):
    """Search Algolia for programs."""
    payload = json.dumps({
        "requests": [{
            "indexName": ALGOLIA_INDEX,
            "params": urllib.parse.urlencode({
                "query": query,
                "filters": "docType:Program",
                "hitsPerPage": hits_per_page,
            })
        }]
    }).encode()

    url = f"https://{ALGOLIA_APP_ID}-dsn.algolia.net/1/indexes/*/queries"
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "X-Algolia-Application-Id": ALGOLIA_APP_ID,
        "X-Algolia-API-Key": ALGOLIA_API_KEY,
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req) as resp:
        data = json.loads(resp.read())
    return data["results"][0]["hits"]


def graphql_query(query, variables):
    """Execute a Terminus GraphQL query."""
    payload = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(TERMINUS_URL, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "X-Api-Key": "lisf49553d5c441652e95697a2c5949f",
    })
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def get_program_episodes(program_id, limit=50):
    """Fetch episodes for a program via GraphQL."""
    query = """
    query GetProgramDetails($id: ID!, $episodeLimit: Int) {
      program: CoremediaProgram(id: $id) {
        title
        programContentCollection: contextSettings {
          document(name: "program.content.collection") {
            __typename
            ... on CoremediaCollection {
              items(limit: $episodeLimit) {
                __typename
                ... on CoremediaAudio {
                  id title duration
                  firstUpdated lastUpdated publicationDate
                  renditions { contentType url }
                }
                ... on CoremediaTeaser {
                  target {
                    __typename
                    ... on CoremediaAudio {
                      id title duration
                      firstUpdated lastUpdated publicationDate
                      renditions { contentType url }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    result = graphql_query(query, {"id": program_id, "episodeLimit": limit})
    if "errors" in result:
        print(f"GraphQL errors: {result['errors']}")
        return []

    program = result.get("data", {}).get("program")
    if not program:
        return []

    settings = program.get("programContentCollection", {})
    doc = settings.get("document") if settings else None
    if not doc:
        return []

    if isinstance(doc, list):
        doc = doc[0] if doc else {}

    episodes = []
    for item in doc.get("items", []):
        if item.get("__typename") == "CoremediaTeaser":
            target = item.get("target")
            if target and target.get("__typename") == "CoremediaAudio":
                episodes.append(target)
        elif item.get("__typename") == "CoremediaAudio":
            episodes.append(item)
        elif item.get("renditions"):
            episodes.append(item)
    return episodes


def get_episode_date(ep):
    """Extract a date string (YYYY-MM-DD) from an episode, converted to Australian time."""
    for field in ("publicationDate", "firstUpdated", "lastUpdated"):
        val = ep.get(field)
        if val and isinstance(val, str):
            try:
                dt = datetime.fromisoformat(val)
                return dt.astimezone(ACDT).strftime("%Y-%m-%d")
            except ValueError:
                return val[:10]
    return None


def format_duration(seconds):
    """Format seconds as H:MM:SS or M:SS."""
    if not seconds:
        return "?"
    h, m = divmod(int(seconds), 3600)
    m, s = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def sanitize_filename(name):
    """Make a string safe for use as a filename."""
    return re.sub(r'[^\w\s\-.]', '', name).strip()[:200]


def download_file(url, filepath):
    """Download a file with progress display."""
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req) as resp:
        total = resp.headers.get("Content-Length")
        total = int(total) if total else None

        with open(filepath, "wb") as f:
            downloaded = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded * 100 // total
                    mb = downloaded / (1024 * 1024)
                    total_mb = total / (1024 * 1024)
                    print(f"\r  [{pct:3d}%] {mb:.1f}/{total_mb:.1f} MB", end="", flush=True)
            print()


def ffmpeg_process(filepath, mp3_path, trim_start=None, trim_end=None):
    """Convert to MP3 and optionally trim using ffmpeg."""
    cmd = ["ffmpeg", "-i", filepath]
    if trim_start:
        cmd += ["-ss", trim_start]
    if trim_end:
        cmd += ["-to", trim_end]
    cmd += ["-codec:a", "libmp3lame", "-q:a", "2", mp3_path, "-y", "-loglevel", "warning"]
    try:
        subprocess.run(cmd, check=True)
        os.remove(filepath)
        return mp3_path
    except FileNotFoundError:
        print("  ffmpeg not found, skipping conversion/trim")
        return filepath
    except subprocess.CalledProcessError:
        print("  ffmpeg processing failed, keeping original")
        return filepath


def download_episode(episode, output_dir, trim_start=None, trim_end=None):
    """Download a single episode's audio, convert to MP3, and optionally trim."""
    renditions = episode.get("renditions", [])
    audio_url = None
    for r in renditions:
        if "audio" in (r.get("contentType") or "") and r.get("url"):
            audio_url = r["url"]
            break

    if not audio_url:
        print("  No audio URL found, skipping")
        return False

    title = sanitize_filename(episode.get("title", episode["id"]))
    date = get_episode_date(episode)
    date_prefix = f"{date} - " if date else ""
    mp3_path = os.path.join(output_dir, f"{date_prefix}{title}.mp3")

    if os.path.exists(mp3_path):
        print("  Already downloaded, skipping")
        return True

    is_mp3 = "mpeg" in (renditions[0].get("contentType") or "")
    needs_ffmpeg = not is_mp3 or trim_start or trim_end
    ext = ".mp3" if is_mp3 else ".m4a"
    filepath = os.path.join(output_dir, f"{date_prefix}{title}{ext}")

    print(f"  Downloading: {audio_url}")
    download_file(audio_url, filepath)

    if needs_ffmpeg:
        actions = []
        if not is_mp3:
            actions.append("Converting to MP3")
        if trim_start or trim_end:
            actions.append(f"Trimming ({trim_start or '0:00'} - {trim_end or 'end'})")
        print(f"  {', '.join(actions)}...")
        out_path = mp3_path if filepath != mp3_path else filepath + ".tmp.mp3"
        ffmpeg_process(filepath, out_path, trim_start, trim_end)
        if out_path != mp3_path and os.path.exists(out_path):
            os.rename(out_path, mp3_path)

    return True


def prompt(msg, default=None):
    """Prompt user for input with optional default."""
    suffix = f" [{default}]" if default else ""
    val = input(f"{msg}{suffix}: ").strip()
    return val if val else default


def interactive():
    """Interactive mode — walks you through search, select, and download."""
    print("=" * 50)
    print("  ABC Listen Downloader")
    print("=" * 50)

    while True:
        print()
        query = prompt("Search for a show (or 'q' to quit)")
        if not query or query == "q":
            break

        hits = algolia_search(query, hits_per_page=20)
        if not hits:
            print("No shows found. Try again.")
            continue

        print()
        for i, hit in enumerate(hits, 1):
            print(f"  {i}. {hit.get('title', '?')}")

        pick = prompt("\nSelect show #")
        if not pick or not pick.isdigit() or int(pick) < 1 or int(pick) > len(hits):
            print("Invalid selection.")
            continue
        program = hits[int(pick) - 1]
        program_id = program["id"]
        program_title = program.get("title", "Unknown")

        print(f"\nFetching episodes for '{program_title}'...")
        episodes = get_program_episodes(program_id, limit=50)
        if not episodes:
            print("No episodes found.")
            continue

        print()
        for i, ep in enumerate(episodes, 1):
            title = ep.get("title", "?")
            date = get_episode_date(ep) or "?"
            dur = format_duration(ep.get("duration"))
            print(f"  {i:3d}. [{date}] {title} ({dur})")

        print(f"\n  Enter #, range (1-5), 'all', or 'q' to go back.")
        sel = prompt("Select episode(s)")
        if not sel or sel == "q":
            continue

        if sel == "all":
            selected = episodes
        elif "-" in sel:
            try:
                a, b = sel.split("-", 1)
                selected = episodes[int(a) - 1:int(b)]
            except (ValueError, IndexError):
                print("Invalid range.")
                continue
        elif sel.isdigit():
            idx = int(sel) - 1
            if 0 <= idx < len(episodes):
                selected = [episodes[idx]]
            else:
                print("Invalid selection.")
                continue
        else:
            print("Invalid input.")
            continue

        # Trim options
        trim_start = None
        trim_end = None
        if len(selected) == 1 and selected[0].get("duration"):
            print(f"\n  Episode duration: {format_duration(selected[0]['duration'])}")
        if prompt("Trim the audio? (y/n)", "n").lower() in ("y", "yes"):
            ts = prompt("  Start time (e.g. 5:00, or Enter for start of file)")
            te = prompt("  End time (e.g. 30:00, or Enter for end of file)")
            trim_start = ts if ts else None
            trim_end = te if te else None

        # Download
        safe_name = sanitize_filename(program_title) or program_id
        output_dir = f"downloads/{safe_name}"
        os.makedirs(output_dir, exist_ok=True)

        print(f"\nDownloading {len(selected)} episode(s) to {output_dir}/\n")
        success = 0
        for i, ep in enumerate(selected, 1):
            title = ep.get("title", ep.get("id", "?"))
            date = get_episode_date(ep) or "?"
            print(f"[{i}/{len(selected)}] [{date}] {title}")
            if download_episode(ep, output_dir, trim_start, trim_end):
                success += 1

        print(f"\nDone: {success}/{len(selected)} episodes downloaded to {output_dir}/")


if __name__ == "__main__":
    interactive()
