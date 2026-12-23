import csv
import datetime as dt
import json
import os
import re
import smtplib
import sqlite3
import unicodedata
from collections import Counter
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
GMAIL_SENDER = os.environ.get("GMAIL_SENDER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
GMAIL_RECEIVER = os.environ.get("GMAIL_RECEIVER", "").strip()

DB_PATH = "radar.db"
REPORTS_DIR = "reports"
BLOCKLIST_PATH = "engellenen_kanallar.txt"  # Begenilmeyen, bir daha gosterilmeyecek kanallar

# Temel kriterler
MAX_SUBSCRIBERS = 20_000
MIN_LONGFORM_SEC = 480  # 8 dakika
MAX_LONGFORM_SEC = 3600  # 60 dakika, daha uzun videolar sayilmaz
RECENT_DAYS = 30
SEARCH_WINDOW_DAYS = 90

# Tutarlilik (tek videoda patlama degil, oturmus format)
MIN_RECENT_LONG_VIDEOS = 2          # Son 30 gunde en az 2 uzun (8-60 dk) video
MIN_MEDIAN_RECENT_VIEWS = 2_000     # Son 30 gundeki uzun videolarin medyan izlenmesi
MIN_SECOND_BEST_VIEWS = 1_500       # En iyi 2. uzun videonun tabani (tek hit eleme)
MIN_SECOND_TO_BEST_RATIO = 0.15     # 2. video, en iyi videonun en az %15'i kadar izlenmeli
MAX_CHANNEL_CHECKS_PER_SCOPE = 150  # Kota korumasi (kanal basina ~2 birim, gunluk kota 10.000)

# Daha once bulunan kanallar, aramada cikmasalar da her gun yeniden kontrol edilir
TRACK_DAYS = 60                     # Bu kadar gundur kritere uymayan kanal takipten duser
MAX_TRACKED_PER_SCOPE = 300         # Kota korumasi (kanal basina ~2 birim)

# "Hizli buyuyor" isareti: abone artisi, radar.db'deki eski kayitlarla karsilastirilir
GROWTH_WINDOW_DAYS = 14             # En fazla bu kadar eski kayda bakilir
GROWTH_MIN_DAYS = 2                 # Daha kisa arada yuzde guvenilir degil
GROWTH_MIN_WEEKLY_PCT = 15.0        # Haftalik hiza cevrilmis abone artisi
GROWTH_MIN_NEW_SUBS = 25            # Cok kucuk kanallarda yaniltici yuzdeyi eler

# YouTube aramasi: medium = 4-20 dk, long = 20 dk ustu
SEARCH_DURATIONS = ("medium", "long")

# Kanal adinda ayri bir kelime olarak gecerse elenir ("BBC Earth" gibi)
BLOCKED_BRANDS = (
    "netflix", "pbs", "kurzgesagt", "veritasium", "vsauce", "bbc", "cnn",
    "national geographic", "cnbc", "bloomberg",
)

# Gunluk dilde de gecen adlar: yalnizca kanal adi birebir buysa elenir
BLOCKED_EXACT_NAMES = {
    "frontline", "nova", "ted-ed", "oversimplified", "vox", "vice", "history",
}

SCOPES = {
    "faceless_doc_CONSISTENT": {
        "regionCode": "US",
        "relevanceLanguage": "en",
        "order": "relevance",
        "queries": [
            "dark history documentary explained",
            "case study mystery explained",
            "animated documentary full",
            "iceberg explained",
        ],
        "max_results_per_query": 25,
    },
    "faceless_science_CONSISTENT": {
        "regionCode": "US",
        "relevanceLanguage": "en",
        "order": "relevance",
        "queries": [
            "3d simulation explained",
            "physics paradox explained",
            "space visualization documentary",
            "how it works 3d animation",
        ],
        "max_results_per_query": 25,
    },
}

FACELESS_POSITIVE = (
    "explained", "animated", "animation", "3d", "simulation",
    "history", "mystery", "psychology", "documentary",
    "visualized", "case study", "case file", "unsolved", "iceberg",
)

FACELESS_NEGATIVE = (
    "vlog", "grwm", "mukbang", "facecam", "reaction", "podcast",
    "unboxing", "haul", "live stream", "get ready with me",
    "#shorts", "#short", "shorts",
)

# Yalnizca baslikta aranir: program/yazilim egitimi videolari
TUTORIAL_TITLE_WORDS = ("tutorial",)

# Video basliginda ya da kanal adinda aranir: tam film yayinlayan kanallar
FULL_MOVIE_PATTERN = re.compile(r"\bfull[\s-]+(?:length\s+)?(?:movies?|films?)\b", re.IGNORECASE)

STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "what", "why",
    "how", "into", "your", "you", "are", "was", "were", "have", "has",
    "about", "all", "not", "but", "can", "will", "just", "more", "most",
    "part", "episode", "official", "video", "shorts", "yt",
}


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS channel_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            channel_title TEXT NOT NULL,
            subscribers INTEGER NOT NULL,
            recent_30d_long_count INTEGER NOT NULL,
            median_30d_views REAL NOT NULL,
            second_best_30d_views INTEGER NOT NULL,
            max_30d_views INTEGER NOT NULL,
            consistency_score REAL NOT NULL,
            pattern TEXT NOT NULL,
            sample_title TEXT NOT NULL,
            sample_url TEXT NOT NULL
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


def median_val(values: list[int]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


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


def is_tutorial(title: str) -> bool:
    low = title.lower()
    return any(word in low for word in TUTORIAL_TITLE_WORDS)


def is_full_movie(title: str) -> bool:
    return bool(FULL_MOVIE_PATTERN.search(title or ""))


def is_english_video(snippet: dict) -> bool:
    lang = snippet.get("defaultAudioLanguage") or snippet.get("defaultLanguage") or ""
    if lang and not lang.lower().startswith("en"):
        return False
    # Dil etiketi yoksa ya da yanlissa: basliktaki harflerin cogu Latin olmali
    letters = [ch for ch in snippet.get("title", "") if ch.isalpha()]
    latin = [ch for ch in letters if "LATIN" in unicodedata.name(ch, "")]
    return len(latin) >= 0.8 * len(letters)


def is_blocked_channel(channel_title: str) -> bool:
    low = (channel_title or "").lower().strip()
    if low in BLOCKED_EXACT_NAMES or is_full_movie(low):
        return True
    return any(re.search(rf"\b{re.escape(b)}\b", low) for b in BLOCKED_BRANDS)


def load_blocked_channel_ids(path: str = BLOCKLIST_PATH) -> set[str]:
    """Engel listesindeki kanal kimlikleri. Satir: "UC... kanal adi", # ile baslayan satir nottur."""
    if not os.path.exists(path):
        print(f"UYARI: {path} bulunamadi, engel listesi bos sayildi.")
        return set()
    blocked = set()
    with open(path, encoding="utf-8-sig") as f:
        for number, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            channel_id = line.split()[0]
            if re.fullmatch(r"UC[\w-]{22}", channel_id, re.ASCII):
                blocked.add(channel_id)
            else:
                print(f"UYARI: {path} satir {number} gecersiz kanal kimligi, atlandi: {line}")
    return blocked


def yt_get_json(endpoint: str, params: dict) -> dict:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{query}"
    with urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search_candidate_channels(
    query: str,
    region_code: str,
    relevance_lang: str,
    order: str,
    max_results: int,
    published_after_iso: str,
    video_duration: str,
) -> list[str]:
    data = yt_get_json(
        "search",
        {
            "key": YOUTUBE_API_KEY,
            "part": "snippet",
            "q": query,
            "type": "video",
            "videoDuration": video_duration,
            "order": order,
            "publishedAfter": published_after_iso,
            "regionCode": region_code,
            "relevanceLanguage": relevance_lang,
            "maxResults": max_results,
        },
    )
    cids = []
    for item in data.get("items", []):
        cid = item.get("snippet", {}).get("channelId")
        ctitle = item.get("snippet", {}).get("channelTitle", "")
        if cid and not is_blocked_channel(ctitle):
            cids.append(cid)
    return cids


def fetch_channel_profiles(channel_ids: list[str]) -> dict[str, dict]:
    profiles: dict[str, dict] = {}
    unique_ids = [cid for cid in dict.fromkeys(channel_ids) if cid]
    for i in range(0, len(unique_ids), 50):
        chunk = unique_ids[i:i + 50]
        data = yt_get_json(
            "channels",
            {
                "key": YOUTUBE_API_KEY,
                "part": "snippet,statistics,contentDetails",
                "id": ",".join(chunk),
            },
        )
        for item in data.get("items", []):
            cid = item.get("id", "")
            title = item.get("snippet", {}).get("title", "")
            if is_blocked_channel(title):
                continue
            stats = item.get("statistics", {})
            hidden = bool(stats.get("hiddenSubscriberCount", False))
            subs = -1 if hidden else int(stats.get("subscriberCount", 0) or 0)
            uploads_id = (
                item.get("contentDetails", {})
                .get("relatedPlaylists", {})
                .get("uploads", "")
            )
            profiles[cid] = {
                "title": title,
                "subscribers": subs,
                "uploads_playlist": uploads_id,
            }
    return profiles


def evaluate_30d_longform_consistency(
    uploads_playlist_id: str,
    subscribers: int,
    cutoff_utc: dt.datetime,
) -> dict | None:
    if not uploads_playlist_id:
        return None

    pl_data = yt_get_json(
        "playlistItems",
        {
            "key": YOUTUBE_API_KEY,
            "part": "contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
        },
    )
    recent_ids = []
    for item in pl_data.get("items", []):
        cd = item.get("contentDetails", {})
        vid = cd.get("videoId")
        pub_raw = cd.get("videoPublishedAt", "")
        if not vid or not pub_raw:
            continue
        try:
            pub_dt = dt.datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
        except Exception:
            continue
        if pub_dt >= cutoff_utc:
            recent_ids.append(vid)

    if len(recent_ids) < MIN_RECENT_LONG_VIDEOS:
        return None

    long_videos = []
    for i in range(0, len(recent_ids), 50):
        chunk = recent_ids[i:i + 50]
        v_data = yt_get_json(
            "videos",
            {
                "key": YOUTUBE_API_KEY,
                "part": "snippet,statistics,contentDetails",
                "id": ",".join(chunk),
            },
        )
        for item in v_data.get("items", []):
            dur = parse_iso8601_duration(item.get("contentDetails", {}).get("duration", ""))
            if not MIN_LONGFORM_SEC <= dur <= MAX_LONGFORM_SEC:
                continue
            snippet = item.get("snippet", {})
            title = snippet.get("title", "")
            desc = snippet.get("description", "")
            if not is_english_video(snippet) or is_tutorial(title) or is_full_movie(title):
                continue
            if not is_faceless_candidate(title, desc):
                continue
            views = int(item.get("statistics", {}).get("viewCount", 0) or 0)
            long_videos.append(
                {
                    "video_id": item.get("id", ""),
                    "title": title,
                    "views": views,
                    "url": f"https://www.youtube.com/watch?v={item.get('id', '')}",
                }
            )

    if len(long_videos) < MIN_RECENT_LONG_VIDEOS:
        return None

    long_videos.sort(key=lambda x: x["views"], reverse=True)
    views_list = [x["views"] for x in long_videos]
    med_views = median_val(views_list)
    second_best = views_list[1]
    max_views = views_list[0]

    if med_views < MIN_MEDIAN_RECENT_VIEWS or second_best < MIN_SECOND_BEST_VIEWS:
        return None
    if second_best < max_views * MIN_SECOND_TO_BEST_RATIO:
        return None

    ratio_to_sub = med_views / max(subscribers, 1)
    balance = second_best / max(max_views, 1)
    consistency_score = round(ratio_to_sub * (0.5 + balance) * len(long_videos), 2)

    top_video = long_videos[0]
    return {
        "recent_30d_long_count": len(long_videos),
        "median_30d_views": round(med_views, 1),
        "second_best_30d_views": second_best,
        "max_30d_views": max_views,
        "consistency_score": consistency_score,
        "pattern": extract_pattern(top_video["title"]),
        "sample_title": top_video["title"],
        "sample_url": top_video["url"],
    }


def tracked_channel_ids(conn: sqlite3.Connection, scope_key: str, today: str) -> list[str]:
    """Bu konuda yakin zamanda listeye girmis kanallar, en son gorulenler once."""
    since = (dt.date.fromisoformat(today) - dt.timedelta(days=TRACK_DAYS)).isoformat()
    rows = conn.execute(
        """
        SELECT channel_id FROM channel_snapshots
        WHERE scope_key = ? AND run_date >= ?
        GROUP BY channel_id
        ORDER BY MAX(run_date) DESC, MAX(id) DESC
        LIMIT ?
        """,
        (scope_key, since, MAX_TRACKED_PER_SCOPE),
    ).fetchall()
    return [row[0] for row in rows]


def channel_history(
    conn: sqlite3.Connection, channel_id: str, subscribers: int, today: str
) -> dict:
    """Kanali onceki gunlerin kayitlariyla karsilastirir (bugunku kayitlar sayilmaz)."""
    first_seen = conn.execute(
        "SELECT MIN(run_date) FROM channel_snapshots WHERE channel_id = ? AND run_date < ?",
        (channel_id, today),
    ).fetchone()[0]
    history = {
        "is_new": first_seen is None,
        "first_seen": first_seen or today,
        "is_growing": False,
        "subs_gained": None,
        "growth_days": None,
        "weekly_growth_pct": None,
    }

    today_date = dt.date.fromisoformat(today)
    window_start = (today_date - dt.timedelta(days=GROWTH_WINDOW_DAYS)).isoformat()
    baseline = conn.execute(
        """
        SELECT run_date, subscribers FROM channel_snapshots
        WHERE channel_id = ? AND run_date >= ? AND run_date < ?
        ORDER BY run_date, id LIMIT 1
        """,
        (channel_id, window_start, today),
    ).fetchone()
    if not baseline or baseline[1] <= 0:
        return history

    days = (today_date - dt.date.fromisoformat(baseline[0])).days
    if days < GROWTH_MIN_DAYS:
        return history
    gained = subscribers - baseline[1]
    weekly_pct = round(gained / baseline[1] * 100 * 7 / days, 1)
    history.update(
        subs_gained=gained,
        growth_days=days,
        weekly_growth_pct=weekly_pct,
        is_growing=gained >= GROWTH_MIN_NEW_SUBS and weekly_pct >= GROWTH_MIN_WEEKLY_PCT,
    )
    return history


def channel_marks(row: dict) -> str:
    marks = []
    if row["is_new"]:
        marks.append("[YENİ]")
    if row["is_growing"]:
        marks.append(f"[HIZLI BÜYÜYOR: {row['growth_days']} günde +{row['subs_gained']} abone]")
    return " ".join(marks)


def write_scope_csv(scope_key: str, rows: list[dict]) -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    csv_path = os.path.join(REPORTS_DIR, f"{scope_key}_consistent.csv")
    fieldnames = [
        "channel_id",
        "channel_title",
        "subscribers",
        "recent_30d_long_count",
        "median_30d_views",
        "second_best_30d_views",
        "max_30d_views",
        "consistency_score",
        "pattern",
        "sample_title",
        "sample_url",
        "is_new",
        "first_seen",
        "is_growing",
        "subs_gained",
        "growth_days",
        "weekly_growth_pct",
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
    return csv_path


def write_latest_json(results: dict[str, list[dict]], today: str) -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    json_path = os.path.join(REPORTS_DIR, "latest.json")
    payload = {
        "run_date": today,
        "mode": "global_faceless_consistent_micro",
        "max_subscribers": MAX_SUBSCRIBERS,
        "min_longform_sec": MIN_LONGFORM_SEC,
        "max_longform_sec": MAX_LONGFORM_SEC,
        "min_recent_long_videos": MIN_RECENT_LONG_VIDEOS,
        "scopes": results,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return json_path


def send_gmail_report(results: dict[str, list[dict]], csv_paths: list[str], today: str) -> None:
    if not (GMAIL_SENDER and GMAIL_APP_PASSWORD and GMAIL_RECEIVER):
        print("Gmail secrets eksik, e-posta atlandi.")
        return

    lines = [
        f"YouTube Radar (Tutarli Global Faceless - <=20K Sub, 8-60dk, 30g >=2 uzun) - {today}",
        "",
    ]
    # Ilk 10'a giremeyen isaretli kanallar da gorunsun diye once ozet
    all_rows = [r for rows in results.values() for r in rows]
    for heading, key in (("HIZLI BÜYÜYEN KANALLAR", "is_growing"), ("YENİ KANALLAR", "is_new")):
        marked = {r["channel_id"]: r for r in all_rows if r[key]}
        lines.append(f"*** {heading} ({len(marked)}) ***")
        for r in marked.values():
            growth = f" | {r['growth_days']} günde +{r['subs_gained']} abone" if r["is_growing"] else ""
            lines.append(
                f"- {r['channel_title']} ({r['subscribers']} sub) | "
                f"Medyan:{r['median_30d_views']}{growth} -> {r['sample_url']}"
            )
        lines.append("")

    for scope_key, rows in results.items():
        lines.append(f"=== {scope_key} ===")
        if not rows:
            lines.append("Bu tutarlilik kriterine uyan kanal bulunamadi.")
        for idx, r in enumerate(rows[:10], 1):
            marks = channel_marks(r)
            lines.append(
                f"{idx}. {marks + ' ' if marks else ''}{r['channel_title']} ({r['subscribers']} sub) | "
                f"30g Uzun:{r['recent_30d_long_count']} Medyan:{r['median_30d_views']} "
                f"2.EnIyi:{r['second_best_30d_views']} Skor:{r['consistency_score']} | "
                f"{r['sample_title']} -> {r['sample_url']}"
            )
        lines.append("")

    msg = MIMEMultipart()
    msg["From"] = GMAIL_SENDER
    msg["To"] = GMAIL_RECEIVER
    msg["Subject"] = f"YouTube Radar Tutarli Faceless Raporu ({today})"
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
    published_after_iso = (now - dt.timedelta(days=SEARCH_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff_30d = now - dt.timedelta(days=RECENT_DAYS)

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    blocked_ids = load_blocked_channel_ids()
    print(f"Engellenen kanal sayisi: {len(blocked_ids)}")

    results: dict[str, list[dict]] = {}
    csv_paths: list[str] = []

    for scope_key, cfg in SCOPES.items():
        candidate_cids = []
        seen_cids = set()

        for q in cfg["queries"]:
            for duration in SEARCH_DURATIONS:
                cids = search_candidate_channels(
                    query=q,
                    region_code=cfg["regionCode"],
                    relevance_lang=cfg["relevanceLanguage"],
                    order=cfg["order"],
                    max_results=cfg["max_results_per_query"],
                    published_after_iso=published_after_iso,
                    video_duration=duration,
                )
                for cid in cids:
                    if cid not in seen_cids:
                        seen_cids.add(cid)
                        candidate_cids.append(cid)

        tracked = set(tracked_channel_ids(conn, scope_key, today))
        # Engel hem aramadan gelenlere hem takiptekilere uygulanir
        profiles = fetch_channel_profiles(
            [cid for cid in candidate_cids + sorted(tracked) if cid not in blocked_ids]
        )
        small_cids = [
            cid for cid, p in profiles.items()
            if 0 <= p["subscribers"] <= MAX_SUBSCRIBERS
        ]
        # Takiptekiler sinira takilmaz, sinir yalnizca aramadan gelen yeni adaylar icindir
        tracked_cids = [cid for cid in small_cids if cid in tracked]
        search_cids = [cid for cid in small_cids if cid not in tracked]
        micro_cids = tracked_cids + search_cids[:MAX_CHANNEL_CHECKS_PER_SCOPE]

        print(
            f"[{scope_key}] Aday kanal: {len(profiles)}, <=20K kontrol edilen: {len(micro_cids)} "
            f"(takipteki: {len(tracked_cids)})"
        )

        rows = []
        for cid in micro_cids:
            prof = profiles[cid]
            try:
                metrics = evaluate_30d_longform_consistency(
                    uploads_playlist_id=prof["uploads_playlist"],
                    subscribers=prof["subscribers"],
                    cutoff_utc=cutoff_30d,
                )
            except HTTPError as err:
                # Videolarini kaldiran tek bir kanal butun raporu durdurmasin
                if err.code != 404:
                    raise
                print(f"Kanal atlandi (video listesi yok): {prof['title']}")
                continue
            if not metrics:
                continue

            row = {
                "channel_id": cid,
                "channel_title": prof["title"],
                "subscribers": prof["subscribers"],
                **metrics,
                **channel_history(conn, cid, prof["subscribers"], today),
            }
            rows.append(row)

            conn.execute(
                """
                INSERT INTO channel_snapshots (
                    run_date, scope_key, channel_id, channel_title, subscribers,
                    recent_30d_long_count, median_30d_views, second_best_30d_views,
                    max_30d_views, consistency_score, pattern, sample_title, sample_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    today, scope_key, cid, row["channel_title"], row["subscribers"],
                    row["recent_30d_long_count"], row["median_30d_views"],
                    row["second_best_30d_views"], row["max_30d_views"],
                    row["consistency_score"], row["pattern"], row["sample_title"], row["sample_url"],
                ),
            )

        conn.commit()
        rows.sort(key=lambda r: (r["consistency_score"], r["median_30d_views"]), reverse=True)
        results[scope_key] = rows
        csv_paths.append(write_scope_csv(scope_key, rows))

    write_latest_json(results, today)
    conn.close()

    send_gmail_report(results, csv_paths, today)
    print(f"Tamamlandi ({today}).")


if __name__ == "__main__":
    main()
