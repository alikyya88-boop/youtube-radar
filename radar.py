import csv
import datetime as dt
import json
import os
import re
import smtplib
import sqlite3
from collections import Counter, defaultdict
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from urllib.parse import urlencode
from urllib.request import urlopen

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
GMAIL_SENDER = os.environ.get("GMAIL_SENDER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
GMAIL_RECEIVER = os.environ.get("GMAIL_RECEIVER", "").strip()

DB_PATH = "radar.db"
REPORTS_DIR = "reports"
MIN_LONGFORM_SEC = 480  # 8 dakika

# Küçük/yeni kanal eşiği (patlama aramak için)
MAX_SUBSCRIBERS = 75_000
MIN_VIEWS = 25_000
MIN_VPD = 500.0
PUBLISHED_AFTER_DAYS = 180  # Son 6 ay icinde patlayanlar

CHANNEL_BLOCKLIST = {
    "netflix", "pbs", "frontline", "nova", "ted-ed", "kurzgesagt",
    "veritasium", "vsauce", "oversimplified", "bbc", "cnn", "national geographic",
}

SCOPES = {
    "faceless_doc_BREAKOUT": {
        "regionCode": "US",
        "relevanceLanguage": "en",
        "queries": [
            "dark history documentary explained",
            "why nobody talks about this mystery",
            "animated history story",
        ],
        "max_results_per_query": 18,
    },
    "faceless_science_BREAKOUT": {
        "regionCode": "US",
        "relevanceLanguage": "en",
        "queries": [
            "what happens if you visual simulation",
            "space explained 3d animation",
            "physics paradox explained",
        ],
        "max_results_per_query": 18,
    },
}

FACELESS_POSITIVE = (
    "explained", "animated", "animation", "3d", "simulation",
    "history", "mystery", "psychology", "facts", "documentary",
    "visualized", "case file", "unsolved",
)

FACELESS_NEGATIVE = (
    "vlog", "grwm", "mukbang", "facecam", "reaction", "podcast",
    "unboxing", "haul", "live stream", "get ready with me",
    "#shorts", "#short", "shorts",
)

STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "what", "why",
    "how", "into", "your", "you", "are", "was", "were", "have", "has",
    "about", "all", "not", "but", "can", "will", "just", "more", "most",
    "part", "episode", "official", "video", "shorts", "yt",
}


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS video_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            video_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            channel_title TEXT NOT NULL,
            subscribers INTEGER NOT NULL,
            title TEXT NOT NULL,
            pattern TEXT NOT NULL,
            published_at TEXT NOT NULL,
            duration_sec INTEGER NOT NULL,
            views INTEGER NOT NULL,
            vpd REAL NOT NULL,
            views_per_sub REAL NOT NULL,
            url TEXT NOT NULL
        )
        """
    )
    conn.commit()


def parse_iso8601_duration(duration: str) -> int:
    match = re.fullmatch(
        r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",
        duration or "",
    )
    if not match:
        return 0
    return (
        int(match.group(1) or 0) * 86400
        + int(match.group(2) or 0) * 3600
        + int(match.group(3) or 0) * 60
        + int(match.group(4) or 0)
    )


def extract_pattern(title: str) -> str:
    if title.count("#") >= 4:
        return "hashtag_spam"
    cleaned = re.sub(r"https?://\S+", "", title.lower())
    cleaned = re.sub(r"#\w+", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    tokens = [
        t for t in cleaned.split()
        if len(t) > 2 and t not in STOPWORDS and not t.isdigit()
    ]
    return " ".join(tokens[:4]) if tokens else "faceless_format"


def is_faceless_candidate(title: str, description: str = "") -> bool:
    text = f"{title} {description}".lower()
    if any(bad in text for bad in FACELESS_NEGATIVE):
        return False
    return any(good in text for good in FACELESS_POSITIVE)


def is_blocked_channel(channel_title: str) -> bool:
    low = (channel_title or "").lower()
    return any(b in low for b in CHANNEL_BLOCKLIST)


def yt_get_json(endpoint: str, params: dict) -> dict:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{query}"
    with urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search_videos(query: str, region_code: str, relevance_lang: str, max_results: int, published_after_iso: str) -> list[str]:
    data = yt_get_json(
        "search",
        {
            "key": YOUTUBE_API_KEY,
            "part": "snippet",
            "q": query,
            "type": "video",
            "order": "date",
            "publishedAfter": published_after_iso,
            "regionCode": region_code,
            "relevanceLanguage": relevance_lang,
            "maxResults": max_results,
        },
    )
    return [
        item["id"]["videoId"]
        for item in data.get("items", [])
        if item.get("id", {}).get("videoId")
    ]


def fetch_channel_subscribers(channel_ids: list[str]) -> dict[str, int]:
    subs: dict[str, int] = {}
    unique_ids = [cid for cid in dict.fromkeys(channel_ids) if cid]
    for i in range(0, len(unique_ids), 50):
        chunk = unique_ids[i:i + 50]
        data = yt_get_json(
            "channels",
            {
                "key": YOUTUBE_API_KEY,
                "part": "statistics",
                "id": ",".join(chunk),
            },
        )
        for item in data.get("items", []):
            cid = item.get("id", "")
            stats = item.get("statistics", {})
            hidden = bool(stats.get("hiddenSubscriberCount", False))
            count = int(stats.get("subscriberCount", 0) or 0)
            subs[cid] = -1 if hidden else count
    return subs


def fetch_video_details(video_ids: list[str]) -> list[dict]:
    if not video_ids:
        return []
    now = dt.datetime.now(dt.timezone.utc)
    raw_videos = []
    channel_ids = []

    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i + 50]
        data = yt_get_json(
            "videos",
            {
                "key": YOUTUBE_API_KEY,
                "part": "snippet,statistics,contentDetails",
                "id": ",".join(chunk),
            },
        )
        for item in data.get("items", []):
            snippet = item.get("snippet", {})
            stats = item.get("statistics", {})
            content = item.get("contentDetails", {})

            title = snippet.get("title", "")
            description = snippet.get("description", "")
            channel_title = snippet.get("channelTitle", "")
            channel_id = snippet.get("channelId", "")

            if is_blocked_channel(channel_title):
                continue
            if not is_faceless_candidate(title, description):
                continue

            duration_sec = parse_iso8601_duration(content.get("duration", ""))
            if duration_sec < MIN_LONGFORM_SEC:
                continue

            views = int(stats.get("viewCount", 0) or 0)
            if views < MIN_VIEWS:
                continue

            published_raw = snippet.get("publishedAt", "")
            try:
                pub_dt = dt.datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
                age_days = max((now - pub_dt).total_seconds() / 86400.0, 1.0)
            except Exception:
                age_days = 30.0

            vpd = views / age_days
            if vpd < MIN_VPD:
                continue

            vid = item.get("id", "")
            channel_ids.append(channel_id)
            raw_videos.append(
                {
                    "video_id": vid,
                    "channel_id": channel_id,
                    "channel_title": channel_title,
                    "title": title,
                    "pattern": extract_pattern(title),
                    "published_at": published_raw,
                    "duration_sec": duration_sec,
                    "views": views,
                    "vpd": vpd,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                }
            )

    subs_map = fetch_channel_subscribers(channel_ids)
    results = []
    for v in raw_videos:
        sub_count = subs_map.get(v["channel_id"], -1)
        # Abonesi gizli olanlari veya MAX_SUBSCRIBERS ustundekileri ele
        if sub_count < 0 or sub_count > MAX_SUBSCRIBERS:
            continue
        vps = v["views"] / max(sub_count, 1)
        v["subscribers"] = sub_count
        v["views_per_sub"] = round(vps, 2)
        results.append(v)

    return results


def aggregate_breakouts(videos: list[dict]) -> list[dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for v in videos:
        grouped[v["pattern"]].append(v)

    rows = []
    for pattern, items in grouped.items():
        top = max(items, key=lambda x: (x["views_per_sub"], x["vpd"]))
        channels = Counter(x["channel_id"] for x in items if x["channel_id"])
        rows.append(
            {
                "pattern": pattern,
                "video_count": len(items),
                "unique_channels": len(channels),
                "top_subscribers": top["subscribers"],
                "top_views_per_sub": top["views_per_sub"],
                "top_vpd": round(top["vpd"], 1),
                "sample_channel": top["channel_title"],
                "sample_title": top["title"],
                "sample_url": top["url"],
            }
        )

    rows.sort(
        key=lambda r: (r["top_views_per_sub"], r["top_vpd"], r["unique_channels"]),
        reverse=True,
    )
    return rows


def write_outputs(scope_key: str, rows: list[dict]) -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    csv_path = os.path.join(REPORTS_DIR, f"{scope_key}_formats.csv")
    fieldnames = [
        "pattern", "video_count", "unique_channels", "top_subscribers",
        "top_views_per_sub", "top_vpd", "sample_channel", "sample_title", "sample_url",
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return csv_path


def write_latest_json(niche_results: dict[str, list[dict]], today: str) -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    json_path = os.path.join(REPORTS_DIR, "latest.json")
    payload = {
        "run_date": today,
        "mode": "small_channel_breakout_8dk_plus",
        "max_subscribers": MAX_SUBSCRIBERS,
        "scopes": niche_results,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return json_path


def send_combined_gmail_report(niche_results: dict[str, list[dict]], csv_paths: list[str], today: str) -> None:
    if not (GMAIL_SENDER and GMAIL_APP_PASSWORD and GMAIL_RECEIVER):
        print("Gmail secrets eksik, e-posta atlandi.")
        return

    lines = [f"YouTube Radar (Kucuk Kanal Patlama - 8dk+, <={MAX_SUBSCRIBERS} sub) - {today}", ""]
    for scope_key, rows in niche_results.items():
        lines.append(f"=== {scope_key} ===")
        if not rows:
            lines.append("Kriterlere uyan kucuk kanal patlamasi bulunamadi.")
        for idx, r in enumerate(rows[:10], 1):
            lines.append(
                f"{idx}. [{r['pattern']}] {r['sample_channel']} ({r['top_subscribers']} sub) | "
                f"V/Sub:{r['top_views_per_sub']} VPD:{r['top_vpd']} | "
                f"{r['sample_title']} -> {r['sample_url']}"
            )
        lines.append("")

    msg = MIMEMultipart()
    msg["From"] = GMAIL_SENDER
    msg["To"] = GMAIL_RECEIVER
    msg["Subject"] = f"YouTube Radar Kucuk Kanal Patlama Raporu ({today})"
    msg.attach(MIMEText("\n".join(lines), "plain", "utf-8"))

    for path in csv_paths:
        if os.path.exists(path):
            part = MIMEBase("application", "octet-stream")
            with open(path, "rb") as f:
                part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", f'attachment; filename="{os.path.basename(path)}"')
            msg.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(GMAIL_SENDER, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_SENDER, [GMAIL_RECEIVER], msg.as_string())


def main() -> None:
    if not YOUTUBE_API_KEY:
        raise RuntimeError("YOUTUBE_API_KEY bulunamadi.")

    now = dt.datetime.now(dt.timezone.utc)
    today = now.strftime("%Y-%m-%d")
    published_after_iso = (now - dt.timedelta(days=PUBLISHED_AFTER_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    niche_results: dict[str, list[dict]] = {}
    csv_paths: list[str] = []

    for scope_key, cfg in SCOPES.items():
        candidate_ids = []
        seen_ids = set()

        for q in cfg["queries"]:
            vids = search_videos(
                query=q,
                region_code=cfg["regionCode"],
                relevance_lang=cfg["relevanceLanguage"],
                max_results=cfg["max_results_per_query"],
                published_after_iso=published_after_iso,
            )
            for vid in vids:
                if vid not in seen_ids:
                    seen_ids.add(vid)
                    candidate_ids.append(vid)

        filtered = fetch_video_details(candidate_ids)

        for v in filtered:
            conn.execute(
                """
                INSERT INTO video_snapshots (
                    run_date, scope_key, video_id, channel_id, channel_title,
                    subscribers, title, pattern, published_at, duration_sec,
                    views, vpd, views_per_sub, url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    today, scope_key, v["video_id"], v["channel_id"], v["channel_title"],
                    v["subscribers"], v["title"], v["pattern"], v["published_at"],
                    v["duration_sec"], v["views"], v["vpd"], v["views_per_sub"], v["url"],
                ),
            )
        conn.commit()

        rows = aggregate_breakouts(filtered)
        niche_results[scope_key] = rows
        csv_paths.append(write_outputs(scope_key, rows))

    write_latest_json(niche_results, today)
    conn.close()

    send_combined_gmail_report(niche_results, csv_paths, today)
    print(f"Tamamlandi ({today}).")


if __name__ == "__main__":
    main()
