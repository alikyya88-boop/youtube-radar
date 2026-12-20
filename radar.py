import csv
import datetime as dt
import json
import math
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

# Global yüzsüz (faceless) kanal kapsamları
SCOPES = {
    "faceless_doc_GLOBAL": {
        "regionCode": "US",
        "relevanceLanguage": "en",
        "queries": [
            "dark history documentary explained",
            "why nobody talks about this mystery",
            "animated history story",
        ],
        "min_duration_sec": 480,
        "max_duration_sec": None,
        "max_results_per_query": 12,
    },
    "faceless_science_GLOBAL": {
        "regionCode": "US",
        "relevanceLanguage": "en",
        "queries": [
            "what happens if you visual simulation",
            "space explained 3d animation",
            "physics paradox explained",
        ],
        "min_duration_sec": 300,
        "max_duration_sec": None,
        "max_results_per_query": 12,
    },
    "faceless_shorts_GLOBAL": {
        "regionCode": "GB",
        "relevanceLanguage": "en",
        "queries": [
            "psychology facts you didnt know",
            "satisfying 3d render loop",
            "reddit stories animation",
        ],
        "min_duration_sec": 0,
        "max_duration_sec": 65,
        "max_results_per_query": 12,
    },
}

FACELESS_POSITIVE = (
    "explained", "animated", "animation", "3d", "simulation",
    "history", "mystery", "psychology", "facts", "documentary",
    "loop", "visualized", "case file", "unsolved",
)

FACELESS_NEGATIVE = (
    "vlog", "grwm", "mukbang", "facecam", "reaction", "podcast",
    "unboxing", "haul", "live stream", "get ready with me",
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
            title TEXT NOT NULL,
            pattern TEXT NOT NULL,
            published_at TEXT NOT NULL,
            duration_sec INTEGER NOT NULL,
            views INTEGER NOT NULL,
            vpd REAL NOT NULL,
            url TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_snapshots_scope_date ON video_snapshots(scope_key, run_date)"
    )
    conn.commit()


def parse_iso8601_duration(duration: str) -> int:
    match = re.fullmatch(
        r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",
        duration or "",
    )
    if not match:
        return 0
    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    minutes = int(match.group(3) or 0)
    seconds = int(match.group(4) or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def extract_pattern(title: str) -> str:
    cleaned = re.sub(r"https?://\S+", "", title.lower())
    cleaned = re.sub(r"#\w+", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    tokens = [
        t for t in cleaned.split()
        if len(t) > 2 and t not in STOPWORDS and not t.isdigit()
    ]
    if not tokens:
        return "faceless_format"
    return " ".join(tokens[:4])


def is_faceless_candidate(title: str, description: str = "") -> bool:
    text = f"{title} {description}".lower()
    if any(bad in text for bad in FACELESS_NEGATIVE):
        return False
    return any(good in text for good in FACELESS_POSITIVE)


def yt_get_json(endpoint: str, params: dict) -> dict:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{query}"
    with urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search_videos(query: str, region_code: str, relevance_lang: str, max_results: int) -> list[str]:
    data = yt_get_json(
        "search",
        {
            "key": YOUTUBE_API_KEY,
            "part": "snippet",
            "q": query,
            "type": "video",
            "order": "viewCount",
            "regionCode": region_code,
            "relevanceLanguage": relevance_lang,
            "maxResults": max_results,
        },
    )
    ids = []
    for item in data.get("items", []):
        vid = item.get("id", {}).get("videoId")
        if vid:
            ids.append(vid)
    return ids


def fetch_video_details(video_ids: list[str]) -> list[dict]:
    if not video_ids:
        return []
    results = []
    now = dt.datetime.now(dt.timezone.utc)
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
            if not is_faceless_candidate(title, description):
                continue

            duration_sec = parse_iso8601_duration(content.get("duration", ""))
            views = int(stats.get("viewCount", 0) or 0)
            published_raw = snippet.get("publishedAt", "")
            try:
                pub_dt = dt.datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
                age_days = max((now - pub_dt).total_seconds() / 86400.0, 1.0)
            except Exception:
                age_days = 30.0

            vpd = views / age_days
            vid = item.get("id", "")
            results.append(
                {
                    "video_id": vid,
                    "channel_id": snippet.get("channelId", ""),
                    "channel_title": snippet.get("channelTitle", ""),
                    "title": title,
                    "pattern": extract_pattern(title),
                    "published_at": published_raw,
                    "duration_sec": duration_sec,
                    "views": views,
                    "vpd": vpd,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                }
            )
    return results


def median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return float((s[mid - 1] + s[mid]) / 2.0)


def aggregate_patterns(videos: list[dict]) -> list[dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for v in videos:
        grouped[v["pattern"]].append(v)

    summary = []
    for pattern, items in grouped.items():
        channel_counts = Counter(x["channel_id"] for x in items if x["channel_id"])
        unique_channels = len(channel_counts)
        repeat_channels = sum(1 for c in channel_counts.values() if c >= 2)
        vpds = [x["vpd"] for x in items]
        top_video = max(items, key=lambda x: x["vpd"])

        summary.append(
            {
                "pattern": pattern,
                "video_count": len(items),
                "unique_channels": unique_channels,
                "repeat_channels": repeat_channels,
                "median_vpd": round(median(vpds), 1),
                "sample_channel": top_video["channel_title"],
                "sample_title": top_video["title"],
                "sample_url": top_video["url"],
            }
        )

    summary.sort(
        key=lambda r: (r["repeat_channels"], r["unique_channels"], r["median_vpd"]),
        reverse=True,
    )
    return summary


def write_outputs(scope_key: str, rows: list[dict], today: str) -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    csv_path = os.path.join(REPORTS_DIR, f"{scope_key}_formats.csv")
    fieldnames = [
        "pattern",
        "video_count",
        "unique_channels",
        "repeat_channels",
        "median_vpd",
        "sample_channel",
        "sample_title",
        "sample_url",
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
        "mode": "global_faceless",
        "scopes": niche_results,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return json_path


def send_combined_gmail_report(
    niche_results: dict[str, list[dict]],
    csv_paths: list[str],
    today: str,
) -> None:
    if not (GMAIL_SENDER and GMAIL_APP_PASSWORD and GMAIL_RECEIVER):
        print("Gmail secrets eksik, e-posta atlandi.")
        return

    lines = [f"YouTube Radar (Global Faceless) - {today}", ""]
    for scope_key, rows in niche_results.items():
        lines.append(f"=== {scope_key} ===")
        if not rows:
            lines.append("Uygun faceless format bulunamadi.")
        for idx, r in enumerate(rows[:10], 1):
            lines.append(
                f"{idx}. [{r['pattern']}] Kanal: {r['sample_channel']} | "
                f"K:{r['unique_channels']} T:{r['repeat_channels']} VPD:{r['median_vpd']} | "
                f"{r['sample_title']} -> {r['sample_url']}"
            )
        lines.append("")

    msg = MIMEMultipart()
    msg["From"] = GMAIL_SENDER
    msg["To"] = GMAIL_RECEIVER
    msg["Subject"] = f"YouTube Radar Global Faceless Raporu ({today})"
    msg.attach(MIMEText("\n".join(lines), "plain", "utf-8"))

    for path in csv_paths:
        if os.path.exists(path):
            part = MIMEBase("application", "octet-stream")
            with open(path, "rb") as f:
                part.set_payload(f.read())
            encoders.encode_base64(part)
            part.add_header(
                "Content-Disposition",
                f'attachment; filename="{os.path.basename(path)}"',
            )
            msg.attach(part)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(GMAIL_SENDER, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_SENDER, [GMAIL_RECEIVER], msg.as_string())


def main() -> None:
    if not YOUTUBE_API_KEY:
        raise RuntimeError("YOUTUBE_API_KEY bulunamadi.")

    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    niche_results: dict[str, list[dict]] = {}
    csv_paths: list[str] = []

    for scope_key, cfg in SCOPES.items():
        candidate_ids: list[str] = []
        seen_ids: set[str] = set()

        for q in cfg["queries"]:
            vids = search_videos(
                query=q,
                region_code=cfg["regionCode"],
                relevance_lang=cfg["relevanceLanguage"],
                max_results=cfg["max_results_per_query"],
            )
            for vid in vids:
                if vid not in seen_ids:
                    seen_ids.add(vid)
                    candidate_ids.append(vid)

        details = fetch_video_details(candidate_ids)

        min_dur = cfg.get("min_duration_sec") or 0
        max_dur = cfg.get("max_duration_sec")
        filtered = []
        for v in details:
            d = v["duration_sec"]
            if d < min_dur:
                continue
            if max_dur is not None and d > max_dur:
                continue
            filtered.append(v)

        for v in filtered:
            conn.execute(
                """
                INSERT INTO video_snapshots (
                    run_date, scope_key, video_id, channel_id, channel_title,
                    title, pattern, published_at, duration_sec, views, vpd, url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    today,
                    scope_key,
                    v["video_id"],
                    v["channel_id"],
                    v["channel_title"],
                    v["title"],
                    v["pattern"],
                    v["published_at"],
                    v["duration_sec"],
                    v["views"],
                    v["vpd"],
                    v["url"],
                ),
            )
        conn.commit()

        rows = aggregate_patterns(filtered)
        niche_results[scope_key] = rows
        csv_paths.append(write_outputs(scope_key, rows, today))

    write_latest_json(niche_results, today)
    conn.close()

    send_combined_gmail_report(niche_results, csv_paths, today)
    print(f"Tamamlandi ({today}). {len(csv_paths)} CSV ve latest.json uretildi.")


if __name__ == "__main__":
    main()
