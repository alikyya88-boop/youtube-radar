import argparse
import csv
import json
import os
import re
import smtplib
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from googleapiclient.discovery import build

YOUTUBE_API_KEY = os.environ["YOUTUBE_API_KEY"]
GMAIL_SENDER = os.environ.get("GMAIL_SENDER", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
GMAIL_RECEIVER = os.environ.get("GMAIL_RECEIVER", "")
GOOGLE_SHEETS_CREDENTIALS_JSON = os.environ.get("GOOGLE_SHEETS_CREDENTIALS_JSON", "")
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID", "")

yt = build("youtube", "v3", developerKey=YOUTUBE_API_KEY)

ISO_DUR_RE = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")
TR_CHARS_RE = re.compile(r"[çğıöşüÇĞİÖŞÜ]")
NON_LATIN_HEAVY_RE = re.compile(r"[\u0600-\u06FF\u0400-\u04FF\u4E00-\u9FFF]{5,}")
SHORTS_TAG_RE = re.compile(r"(?:#shorts\b|\bshorts\b)", re.IGNORECASE)

SPAM_TITLE_KEYWORDS = {
    "free robux", "free fire hack", "live stream", "24/7 radio",
    "bedava", "çekiliş", "casino", "bahis", "apk indir", "crack",
}

STOP_WORDS = {
    "ve", "ile", "icin", "için", "bir", "bu", "da", "de", "en", "nasil", "nasıl",
    "ne", "nedir", "the", "and", "for", "with", "of", "in", "to", "a",
}

NICHE_PROFILES = {
    "documentary": {
        "queries": ["belgesel", "tarih", "gizem", "dosyası", "karanlık tarih"],
        "min_duration_sec": 300,
        "min_views": 50_000,
        "region": "TR",
    },
    "faceless": {
        "queries": ["stoacılık", "psikoloji", "zenginlik alışkanlıkları", "animasyon hikaye", "merak edilenler"],
        "min_duration_sec": 180,
        "min_views": 40_000,
        "region": "TR",
    },
    "tech": {
        "queries": ["yapay zeka", "ai araçları", "yazılım", "donanım inceleme", "otomasyon"],
        "min_duration_sec": 180,
        "min_views": 35_000,
        "region": "GLOBAL",
    },
}


def parse_duration_sec(iso_dur: str) -> int:
    m = ISO_DUR_RE.match(iso_dur or "")
    if not m:
        return 0
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def is_clean_long_title(title: str, region: str) -> bool:
    low = (title or "").lower()
    if any(bad in low for bad in SPAM_TITLE_KEYWORDS):
        return False
    if SHORTS_TAG_RE.search(title or ""):
        return False
    if NON_LATIN_HEAVY_RE.search(title or ""):
        return False
    if region == "TR":
        ascii_letters = sum(c.isalpha() and c.isascii() for c in title)
        tr_letters = len(TR_CHARS_RE.findall(title))
        if tr_letters == 0 and ascii_letters > 35:
            return False
    return True


def extract_title_pattern(title: str) -> str:
    low = (title or "").lower()
    low = re.sub(r"https?://\S+", " ", low)
    low = re.sub(r"[^\w\sçğıöşü]", " ", low)
    tokens = [
        t for t in low.split()
        if len(t) > 2 and not t.isdigit() and t not in STOP_WORDS
    ]
    return " ".join(tokens[:4]) if tokens else "genel"


def init_db(path: str = "radar.db") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS video_snapshots (
            video_id TEXT,
            channel_id TEXT,
            niche TEXT,
            region TEXT,
            captured_date TEXT,
            title TEXT,
            published_at TEXT,
            duration_sec INTEGER,
            views INTEGER,
            PRIMARY KEY (video_id, niche, region, captured_date)
        )
    """)
    conn.commit()
    return conn


def cleanup_old_snapshots(conn: sqlite3.Connection, keep_days: int = 90) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).date().isoformat()
    conn.execute("DELETE FROM video_snapshots WHERE captured_date < ?", (cutoff,))
    conn.commit()


def discover_video_ids(queries: list[str], region: str, days: int = 30, pages: int = 1) -> list[str]:
    published_after = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    video_ids = set()

    for q in queries:
        token = None
        for _ in range(pages):
            params = {
                "part": "id",
                "q": q,
                "type": "video",
                "publishedAfter": published_after,
                "order": "viewCount",
                "maxResults": 50,
                "pageToken": token,
            }
            if region != "GLOBAL":
                params["regionCode"] = region
                if region == "TR":
                    params["relevanceLanguage"] = "tr"

            res = yt.search().list(**params).execute()
            for item in res.get("items", []):
                vid = item["id"].get("videoId")
                if vid:
                    video_ids.add(vid)
            token = res.get("nextPageToken")
            if not token:
                break
    return list(video_ids)


def fetch_long_videos(video_ids: list[str], niche: str, region: str, min_duration_sec: int) -> list[dict]:
    rows = []
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        res = yt.videos().list(
            part="snippet,statistics,contentDetails",
            id=",".join(batch),
        ).execute()
        for v in res.get("items", []):
            sn = v["snippet"]
            title = sn.get("title", "")
            if not is_clean_long_title(title, region):
                continue
            cd = v.get("contentDetails", {})
            dur = parse_duration_sec(cd.get("duration", ""))
            if dur <= 60 or dur < min_duration_sec:
                continue
            st = v.get("statistics", {})
            rows.append({
                "video_id": v["id"],
                "channel_id": sn["channelId"],
                "niche": niche,
                "region": region,
                "title": title,
                "published_at": sn["publishedAt"],
                "duration_sec": dur,
                "views": int(st.get("viewCount", 0)),
            })
    return rows


def save_video_snapshots(conn: sqlite3.Connection, today: str, videos: list[dict]) -> None:
    conn.executemany("""
        INSERT OR REPLACE INTO video_snapshots
        (video_id, channel_id, niche, region, captured_date, title, published_at, duration_sec, views)
        VALUES (:video_id, :channel_id, :niche, :region, :captured_date, :title, :published_at, :duration_sec, :views)
    """, [{**v, "captured_date": today} for v in videos])
    conn.commit()


def compute_niche_formats(
    conn: sqlite3.Connection,
    today: str,
    niche: str,
    region: str,
    min_duration_sec: int,
    min_views: int,
) -> list[dict]:
    now_dt = datetime.fromisoformat(f"{today}T00:00:00+00:00")
    cur = conn.cursor()

    rows = cur.execute("""
        SELECT video_id, channel_id, title, published_at, duration_sec, views
        FROM video_snapshots
        WHERE captured_date = ? AND niche = ? AND region = ?
          AND duration_sec >= ? AND views >= ?
    """, (today, niche, region, min_duration_sec, min_views)).fetchall()

    clusters = defaultdict(list)
    channel_hits = defaultdict(int)
    for vid, cid, title, pub_at, dur, views in rows:
        channel_hits[cid] += 1
        try:
            pub_dt = datetime.fromisoformat(pub_at.replace("Z", "+00:00"))
            age_days = max((now_dt - pub_dt).days, 1)
        except Exception:
            age_days = 30
        vpd = views / age_days
        pattern = extract_title_pattern(title)
        clusters[pattern].append({
            "video_id": vid,
            "channel_id": cid,
            "title": title,
            "views": views,
            "vpd": vpd,
            "duration_sec": dur,
        })

    results = []
    for pattern, items in clusters.items():
        unique_channels = {x["channel_id"] for x in items}
        repeat_channels = {cid for cid in unique_channels if channel_hits[cid] >= 2}
        if len(unique_channels) < 2 and not repeat_channels:
            continue

        median_vpd = statistics.median(x["vpd"] for x in items)
        total_views = sum(x["views"] for x in items)
        format_score = (
            median_vpd * 0.02
            + len(unique_channels) * 25
            + len(repeat_channels) * 40
        )
        best = max(items, key=lambda x: x["views"])
        results.append({
            "niche": niche,
            "region": region,
            "pattern": pattern,
            "video_count": len(items),
            "unique_channels": len(unique_channels),
            "repeat_channels": len(repeat_channels),
            "median_vpd": median_vpd,
            "total_views": total_views,
            "format_score": format_score,
            "sample_title": best["title"],
            "sample_url": f"https://www.youtube.com/watch?v={best['video_id']}",
        })

    results.sort(key=lambda r: r["format_score"], reverse=True)
    return results[:15]


def export_formats_csv(rows: list[dict], path: str, today: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fieldnames = [
        "captured_date", "rank", "niche", "region", "pattern",
        "video_count", "unique_channels", "repeat_channels",
        "median_vpd", "total_views", "format_score", "sample_title", "sample_url",
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for idx, r in enumerate(rows, 1):
            writer.writerow({
                "captured_date": today,
                "rank": idx,
                "niche": r["niche"],
                "region": r["region"],
                "pattern": r["pattern"],
                "video_count": r["video_count"],
                "unique_channels": r["unique_channels"],
                "repeat_channels": r["repeat_channels"],
                "median_vpd": round(r["median_vpd"], 1),
                "total_views": r["total_views"],
                "format_score": round(r["format_score"], 2),
                "sample_title": r["sample_title"],
                "sample_url": r["sample_url"],
            })
    return path


def sync_google_sheets(niche_results: dict[str, list[dict]], today: str) -> None:
    if not (GOOGLE_SHEETS_CREDENTIALS_JSON and GOOGLE_SHEET_ID):
        return
    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError:
        return

    creds_info = json.loads(GOOGLE_SHEETS_CREDENTIALS_JSON)
    creds = Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    sh = gspread.authorize(creds).open_by_key(GOOGLE_SHEET_ID)

    for scope_key, rows in niche_results.items():
        tab_name = f"fmt_{scope_key}"[:31]
        try:
            ws = sh.worksheet(tab_name)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=tab_name, rows=200, cols=12)

        header = [
            "captured_date", "rank", "pattern", "video_count",
            "unique_channels", "repeat_channels", "median_vpd",
            "total_views", "format_score", "sample_title", "sample_url",
        ]
        values = [header] + [
            [
                today, idx, r["pattern"], r["video_count"],
                r["unique_channels"], r["repeat_channels"],
                round(r["median_vpd"], 1), r["total_views"],
                round(r["format_score"], 2), r["sample_title"], r["sample_url"],
            ]
            for idx, r in enumerate(rows, 1)
        ]
        ws.clear()
        ws.update("A1", values)


def send_combined_gmail_report(
    niche_results: dict[str, list[dict]],
    csv_paths: list[str],
    today: str,
) -> None:
    if not (GMAIL_SENDER and GMAIL_APP_PASSWORD and GMAIL_RECEIVER):
        print("Gmail ayarları eksik; e-posta gönderimi atlandı.")
        return

    subject = f"YouTube Long Niş & Format Radarı • {today}"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = GMAIL_SENDER
    msg["To"] = GMAIL_RECEIVER

    plain_sections = [subject, ""]
    html_sections = [f"<h2>{subject}</h2>"]
    if GOOGLE_SHEET_ID:
        sheet_url = f"https://docs.google.com/spreadsheets/d/{GOOGLE_SHEET_ID}"
        html_sections.append(f'<p><a href="{sheet_url}">Google Sheets Raporunu Aç</a></p>')

    for scope_key, rows in niche_results.items():
        plain_sections.append(f"--- {scope_key} ---")
        html_sections.append(f"<h3>{scope_key}</h3>")
        if not rows:
            plain_sections.append("Tekrarlayan Long format bulunamadı.\n")
            html_sections.append("<p><i>Tekrarlayan Long format bulunamadı.</i></p>")
            continue

        tr_html = []
        for idx, r in enumerate(rows[:10], 1):
            plain_sections.append(
                f"{idx}. {r['pattern']} | kanal={r['unique_channels']} | "
                f"tekrar={r['repeat_channels']} | vpd={r['median_vpd']:.0f} | {r['sample_url']}"
            )
            tr_html.append(
                f"<tr>"
                f"<td>{idx}</td>"
                f"<td><a href=\"{r['sample_url']}\">{r['pattern']}</a></td>"
                f"<td>{r['unique_channels']}</td>"
                f"<td>{r['repeat_channels']}</td>"
                f"<td>{r['median_vpd']:,.0f}</td>"
                f"<td>{r['format_score']:.1f}</td>"
                f"</tr>"
            )
        plain_sections.append("")
        html_sections.append(
            '<table border="1" cellpadding="6" cellspacing="0" '
            'style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px;">'
            "<thead><tr><th>#</th><th>Format Kalıbı</th><th>Kanal</th>"
            "<th>Tekrar</th><th>Medyan Hız (VPD)</th><th>Skor</th></tr></thead>"
            f"<tbody>{''.join(tr_html)}</tbody></table>"
        )

    msg.set_content("\n".join(plain_sections))
    msg.add_alternative(f"<html><body>{''.join(html_sections)}</body></html>", subtype="html")

    for path in csv_paths:
        if os.path.exists(path):
            with open(path, "rb") as f:
                msg.add_attachment(
                    f.read(),
                    maintype="text",
                    subtype="csv",
                    filename=os.path.basename(path),
                )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(GMAIL_SENDER, GMAIL_APP_PASSWORD)
        smtp.send_message(msg)


def run_all_niches(selected_niches: list[str], pages: int = 1) -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    conn = init_db()
    cleanup_old_snapshots(conn, keep_days=90)

    niche_results = {}
    csv_paths = []

    for niche in selected_niches:
        profile = NICHE_PROFILES[niche]
        region = profile["region"]
        vids = discover_video_ids(profile["queries"], region=region, days=30, pages=pages)
        videos = fetch_long_videos(vids, niche=niche, region=region, min_duration_sec=profile["min_duration_sec"])
        save_video_snapshots(conn, today, videos)

        formats = compute_niche_formats(
            conn, today, niche=niche, region=region,
            min_duration_sec=profile["min_duration_sec"], min_views=profile["min_views"],
        )
        scope_key = f"{niche}_{region}"
        niche_results[scope_key] = formats
        csv_path = f"reports/{scope_key}_formats.csv"
        export_formats_csv(formats, path=csv_path, today=today)
        csv_paths.append(csv_path)

    sync_google_sheets(niche_results, today=today)
    send_combined_gmail_report(niche_results, csv_paths, today=today)
    print(f"Tamamlandı: {len(selected_niches)} niş tarandı ve Gmail raporu gönderildi.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--niches",
        nargs="+",
        choices=list(NICHE_PROFILES.keys()),
        default=list(NICHE_PROFILES.keys()),
    )
    parser.add_argument("--pages", type=int, default=1)
    args = parser.parse_args()
    run_all_niches(args.niches, pages=args.pages)
