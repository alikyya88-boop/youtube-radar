import csv
import datetime as dt
import http.client
import importlib.util
import io
import json
import os
import random
import re
import smtplib
import sqlite3
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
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
FACE_DECISIONS_PATH = "yuz_kararlari.txt"   # Karelerine bakilip yuzlu/yuzsuz denmis kanallar

# Temel kriterler
MAX_SUBSCRIBERS = 50_000
MIN_LONGFORM_SEC = 480  # 8 dakika
MAX_LONGFORM_SEC = 3600  # 60 dakika, daha uzun videolar sayilmaz
RECENT_DAYS = 30

# Tutarlilik (tek videoda patlama degil, oturmus format)
MIN_RECENT_LONG_VIDEOS = 2          # Son 30 gunde en az 2 uzun (8-60 dk) video
MIN_MEDIAN_RECENT_VIEWS = 2_000     # Son 30 gundeki uzun videolarin medyan izlenmesi
MIN_SECOND_BEST_VIEWS = 1_500       # En iyi 2. uzun videonun tabani (tek hit eleme)
MIN_SECOND_TO_BEST_RATIO = 0.15     # 2. video, en iyi videonun en az %15'i kadar izlenmeli
STRONG_SECOND_VIEWS = 20_000        # 2. video bu kadar izlendiyse oran kurali uygulanmaz
FRESH_VIDEO_DAYS = 2                # Bundan yeni video, medyan sinirina ulasana kadar sayilmaz

# Para kazanma ihtimali: YouTube'un reklam geliri sartlari. Onayin kendisi disaridan gorunmez,
# bu yuzden sonuc bir tahmindir. Sartlari gecmeyen kanal gosterilmez ama takipte kalir.
# https://support.google.com/youtube/answer/72851
EARNING_MIN_SUBSCRIBERS = 1_000
EARNING_MIN_WATCH_HOURS = 4_000     # Son 12 ayda, Shorts haric
EARNING_WINDOW_DAYS = 365
ASSUMED_WATCH_SEC = 240             # Izlenme basina ortalama 4 dakika (varsayim)
ASSUMED_WATCH_SHARE = 0.5           # Kisa videoda en fazla videonun yarisi

# Daha once bulunan kanallar, aramada cikmasalar da her gun yeniden kontrol edilir
TRACK_DAYS = 60                     # Bu kadar gundur kritere uymayan kanal takipten duser
MAX_TRACKED = 1800                  # Kota korumasi (kanal basina 2-3 birim, gunluk 10.000 birimin altinda kalir)

# "Hizli buyuyor" isareti: abone artisi, radar.db'deki eski kayitlarla karsilastirilir
GROWTH_WINDOW_DAYS = 14             # En fazla bu kadar eski kayda bakilir
GROWTH_MIN_DAYS = 2                 # Daha kisa arada yuzde guvenilir degil
GROWTH_MIN_WEEKLY_PCT = 15.0        # Haftalik hiza cevrilmis abone artisi
GROWTH_MIN_NEW_SUBS = 25            # Cok kucuk kanallarda yaniltici yuzdeyi eler

MAX_SUMMARY_ROWS = 30               # E-posta ozetindeki en fazla kanal

# Gecici ag ve sunucu hatalarinda istek yeniden denenir
API_RETRY_WAITS = (2, 8)            # Denemeler arasindaki bekleme (saniye)
MAX_FAILED_CHANNELS = 10            # Art arda bu kadar kanal okunamazsa sorun geneldir, tarama biter

# OSError: baglanti ve zaman asimi hatalari (URLError dahil); HTTPException: yarim kalan yanit
NETWORK_ERRORS = (OSError, http.client.HTTPException)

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

# Konudan bagimsiz kesif: arama cumlesi yerine YouTube kategorileri taranir.
# Her arama, son haftalardan rastgele secilen kisa bir zaman dilimindeki en cok izlenen
# videolari ister. Dilim kisa oldugu icin buyuk kanallar listeyi doldurmaz, kucukler de gorunur.
# YouTube gunde en fazla 100 aramaya izin veriyor; bir calistirma 50 arama yapar.
DISCOVERY_SCOPE = "genel_KESIF"
DISCOVERY_CATEGORIES = {
    "1": "Film ve animasyon", "2": "Otomobil", "10": "Muzik", "15": "Hayvanlar",
    "17": "Spor", "19": "Seyahat", "22": "Insanlar ve bloglar", "23": "Komedi",
    "24": "Eglence", "25": "Haber", "26": "Nasil yapilir", "27": "Egitim",
    "28": "Bilim ve teknoloji",
}
DISCOVERY_CROWDED = ("22", "24", "27", "28")  # En kalabalik kategoriler fazladan taranir
DISCOVERY_CROWDED_EXTRA = 3                  # Bu kategoriler icin fazladan dilim sayisi
DISCOVERY_QUERY = "the|how|why"              # Konu degil dil icin: Ingilizce sonuclari one cikarir
DISCOVERY_WINDOW_HOURS = 2
DISCOVERY_MIN_AGE_DAYS = 2                   # Daha yeni videolar henuz izlenme toplamamistir
DISCOVERY_MAX_AGE_DAYS = 28
DISCOVERY_MAX_CHECKS = 1200                  # Kota korumasi (kanal basina ~2 birim)

GAMING_CATEGORY_ID = "20"
NON_GAMING_TOPICS = {"Knowledge", "Military"}

# Kanalin "Videolar" sekmesi. Tum yuklemeler listesi (UU...) Shorts videolarini ve canli yayin
# kayitlarini da icerir; dikey canli yayin yapan Shorts kanallari bu yuzden listeye giriyordu.
VIDEOS_TAB_PREFIX = "UULF"

# Yuz kontrolu: YouTube'un her videodan otomatik aldigi 3 kareye bakilir. Ayni kisi, bakilan
# videolarin yarisindan fazlasinda gorunuyorsa kanalin sunucusu sayilir ve kanal elenir.
# Belgesellerdeki her videoda degisen fotograflar ve oyuncular bu yuzden kanali eletmez.
# Robot yalnizca acik olanlari eler. Kalan kanallar, karelerine bakilip yuz_kararlari.txt
# dosyasina "yuzsuz" yazilana kadar listeye ve e-postaya girmez, raporda "yuz_bekleyen" olarak durur.
FACE_CHECK_VIDEOS = 8
FACE_FRAMES = ("hq1", "hq2", "hq3")
FACE_MIN_SCORE = 0.1
FACE_SAME_PERSON_DISTANCE = 0.5
FACE_HOST_SHARE = 0.5                # Bundan fazlasi: yuzunu gosteren kanal
# Sayilan uzun videolar az olunca geri kalan yeri sunucusuz Shorts videolari doldurabilir;
# bu yuzden uzun videolara ayrica kendi iclerinde de bakilir.
FACE_LONG_HOST_SHARE = 0.6
FACE_LONG_MIN_VIDEOS = 3

# Dil etiketi olmayan videolarda Ingilizceyi tanimak icin sik kullanilan kelimeler
ENGLISH_COMMON_WORDS = {
    "the", "and", "of", "to", "in", "is", "for", "with", "this", "that",
    "how", "why", "what", "you", "from", "was", "are", "it", "on", "we",
}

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
            sample_url TEXT NOT NULL,
            likely_earning INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    # Eski veritabaninda sutun yok; o kayitlarin hepsi listeye girmis kanallardir
    columns = {row[1] for row in conn.execute("PRAGMA table_info(channel_snapshots)")}
    if "likely_earning" not in columns:
        conn.execute(
            "ALTER TABLE channel_snapshots ADD COLUMN likely_earning INTEGER NOT NULL DEFAULT 1"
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


def is_horizontal(item: dict) -> bool:
    """Boyutu bilinmeyen video yatay sayilir. Boyut yalnizca istekte maxWidth varsa gelir."""
    player = item.get("player", {})
    width, height = player.get("embedWidth"), player.get("embedHeight")
    return not (width and height) or float(width) > float(height)


def is_gaming_video(item: dict) -> bool:
    """Kelimeye degil, YouTube'un kendi kategori ve konu etiketlerine bakar.

    YouTube, savas haritali ya da animasyonlu tarih videolarina da oyun etiketi koyabiliyor. Bu
    yuzden "bilgi" ya da "askeri" etiketi de tasiyan video, oyun kategorisinde degilse oyun sayilmaz.
    """
    if item.get("snippet", {}).get("categoryId") == GAMING_CATEGORY_ID:
        return True
    topics = [t.rsplit("/", 1)[-1] for t in item.get("topicDetails", {}).get("topicCategories", [])]
    if NON_GAMING_TOPICS.intersection(topics):
        return False
    return any(re.search(r"(?:^|[_-])games?(?:$|_)", t, re.IGNORECASE) for t in topics)


def is_full_movie(title: str) -> bool:
    return bool(FULL_MOVIE_PATTERN.search(title or ""))


def is_english_video(snippet: dict) -> bool:
    lang = snippet.get("defaultAudioLanguage") or snippet.get("defaultLanguage") or ""
    if lang and not lang.lower().startswith("en"):
        return False
    # Dil etiketi yoksa ya da yanlissa: basliktaki harflerin cogu Latin olmali
    letters = [ch for ch in snippet.get("title", "") if ch.isalpha()]
    latin = [ch for ch in letters if "LATIN" in unicodedata.name(ch, "")]
    if len(latin) < 0.8 * len(letters):
        return False
    if lang:
        return True
    text = f"{snippet.get('title', '')} {snippet.get('description', '')}".lower()
    words = re.findall(r"[^\W\d_]+", re.sub(r"https?://\S+", " ", text))[:200]
    if len(words) < 8:
        return True  # Karar vermeye yetecek metin yok
    return sum(w in ENGLISH_COMMON_WORDS for w in words) >= 0.08 * len(words)


def is_blocked_channel(channel_title: str) -> bool:
    low = (channel_title or "").lower().strip()
    if low in BLOCKED_EXACT_NAMES or is_full_movie(low):
        return True
    return any(re.search(rf"\b{re.escape(b)}\b", low) for b in BLOCKED_BRANDS)


class FaceChecker:
    """Kanalin videolarinda tekrar tekrar gorunen gercek bir kisi var mi?"""

    def __init__(self) -> None:
        import dlib

        package = importlib.util.find_spec("face_recognition_models")
        models = os.path.join(package.submodule_search_locations[0], "models")
        self.detector = dlib.get_frontal_face_detector()
        self.landmarks = dlib.shape_predictor(
            os.path.join(models, "shape_predictor_5_face_landmarks.dat")
        )
        self.encoder = dlib.face_recognition_model_v1(
            os.path.join(models, "dlib_face_recognition_resnet_model_v1.dat")
        )

    def faces(self, jpeg: bytes) -> list:
        import numpy as np
        from PIL import Image

        # Kucuk kareyi buyutmek, kosede kucuk duran yuzleri de buldurur
        image = np.array(Image.open(io.BytesIO(jpeg)).convert("RGB").resize((960, 720)))
        boxes, _, _ = self.detector.run(image, 0, FACE_MIN_SCORE)
        return [
            np.array(self.encoder.compute_face_descriptor(image, self.landmarks(image, box)))
            for box in boxes
        ]

    def shows_host(self, video_ids: list[str], long_count: int) -> bool:
        """Ayni kisi videolarin cogunda gorunuyor mu? Ilk long_count video, sayilan uzun videolardir."""
        import numpy as np

        jobs = [(vid, frame) for vid in video_ids for frame in FACE_FRAMES]
        with ThreadPoolExecutor(8) as pool:
            images = list(pool.map(lambda job: fetch_frame(*job), jobs))
        checked = {vid for (vid, _), image in zip(jobs, images) if image}
        found = [
            (vid, face)
            for (vid, _), image in zip(jobs, images) if image
            for face in self.faces(image)
        ]
        long_ids = set(video_ids[:long_count])
        for _, face in found:
            seen_in = {
                vid for vid, other in found
                if np.linalg.norm(face - other) < FACE_SAME_PERSON_DISTANCE
            }
            if len(seen_in) >= 2 and len(seen_in) > len(checked) * FACE_HOST_SHARE:
                return True
            seen_in &= long_ids
            if (
                len(seen_in) >= FACE_LONG_MIN_VIDEOS
                and len(seen_in) > len(checked & long_ids) * FACE_LONG_HOST_SHARE
            ):
                return True
        return False


def fetch_frame(video_id: str, frame: str) -> bytes | None:
    try:
        with urlopen(f"https://i.ytimg.com/vi/{video_id}/{frame}.jpg", timeout=20) as resp:
            return resp.read()
    except NETWORK_ERRORS:
        return None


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


def load_face_decisions(path: str = FACE_DECISIONS_PATH) -> dict[str, tuple[bool, str]]:
    """Kanal kimligi -> (yuzunu gosteriyor mu, karar gunu ya da "").

    Satir: "UC... yuzsuz 2026-12-24 kanal adi". Tarih, kanali ertesi e-postada yeni saydirir;
    daha once listede gosterilmis kanallarda yazilmaz.
    """
    if not os.path.exists(path):
        print(f"UYARI: {path} bulunamadi, butun kanallar yuz kontrolu bekleyecek.")
        return {}
    decisions = {}
    with open(path, encoding="utf-8-sig") as f:
        for number, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.match(
                r"(UC[\w-]{22})\s+(yuzlu|yuzsuz)(?:\s+(\d{4}-\d{2}-\d{2}))?(?:\s|$)", line, re.ASCII
            )
            if match:
                decisions[match[1]] = (match[2] == "yuzlu", match[3] or "")
            else:
                print(f"UYARI: {path} satir {number} okunamadi, atlandi: {line}")
    return decisions


def yt_get_json(endpoint: str, params: dict) -> dict:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{query}"
    for wait in (*API_RETRY_WAITS, None):
        try:
            with urlopen(url, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except NETWORK_ERRORS as err:
            # 4xx (kota, silinmis kanal) tekrar denemekle duzelmez
            if wait is None or (isinstance(err, HTTPError) and err.code < 500):
                raise
            time.sleep(wait)


def describe_error(err: Exception) -> str:
    return f"HTTP {err.code}" if isinstance(err, HTTPError) else type(err).__name__


def is_quota_error(err: Exception) -> bool:
    return isinstance(err, HTTPError) and err.code in (403, 429)


def search_candidate_channels(
    query: str,
    region_code: str,
    relevance_lang: str,
    order: str,
    max_results: int,
    published_after_iso: str,
    video_duration: str,
    published_before_iso: str | None = None,
    category_id: str | None = None,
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
            "publishedBefore": published_before_iso,
            "videoCategoryId": category_id,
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


def discovery_searches(now: dt.datetime) -> list[dict]:
    searches = []
    for category_id in (*DISCOVERY_CATEGORIES, *DISCOVERY_CROWDED * DISCOVERY_CROWDED_EXTRA):
        for duration in SEARCH_DURATIONS:
            age_hours = random.uniform(DISCOVERY_MIN_AGE_DAYS * 24, DISCOVERY_MAX_AGE_DAYS * 24)
            end = now - dt.timedelta(hours=age_hours)
            start = end - dt.timedelta(hours=DISCOVERY_WINDOW_HOURS)
            searches.append(
                {
                    "query": DISCOVERY_QUERY,
                    "region_code": "US",
                    "relevance_lang": "en",
                    "order": "viewCount",
                    "max_results": 50,
                    "published_after_iso": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "published_before_iso": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "video_duration": duration,
                    "category_id": category_id,
                }
            )
    return searches


def run_searches(searches: list[dict]) -> tuple[list[str], int]:
    """Bulunan kanallar ve basarili arama sayisi. Arama hatasi raporu durdurmaz."""
    found: list[str] = []
    succeeded = 0
    for params in searches:
        try:
            found += search_candidate_channels(**params)
            succeeded += 1
        except NETWORK_ERRORS as err:
            label = params.get("category_id") or params["query"]
            print(f"UYARI: arama yapilamadi ({label}): {describe_error(err)}")
            if is_quota_error(err):
                print("UYARI: gunluk arama siniri dolmus olabilir, kalan aramalar atlandi.")
                break
    return list(dict.fromkeys(found)), succeeded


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


def watch_hours(items: list[dict]) -> float:
    """Videolarin tahmini toplam izlenme saati."""
    total_sec = 0.0
    for item in items:
        duration = parse_iso8601_duration(item.get("contentDetails", {}).get("duration", ""))
        views = int(item.get("statistics", {}).get("viewCount", 0) or 0)
        total_sec += views * min(ASSUMED_WATCH_SEC, duration * ASSUMED_WATCH_SHARE)
    return total_sec / 3600


def is_likely_earning(subscribers: int, recent_items: list[dict], older_ids: list[str]) -> bool:
    """Kanal reklam geliri sartlarini buyuk olasilikla geciyor mu?

    older_ids: son 30 gunden eski, son 12 ay icindeki videolar (en fazla 50). Yalnizca son 30
    gunun videolari yetmezse sorulur, boylece cogu kanal icin fazladan kota harcanmaz.
    """
    if subscribers < EARNING_MIN_SUBSCRIBERS:
        return False
    hours = watch_hours(recent_items)
    if hours < EARNING_MIN_WATCH_HOURS and older_ids:
        data = yt_get_json(
            "videos",
            {
                "key": YOUTUBE_API_KEY,
                "part": "statistics,contentDetails",
                "id": ",".join(older_ids),
            },
        )
        hours += watch_hours(data.get("items", []))
    return hours >= EARNING_MIN_WATCH_HOURS


def evaluate_30d_longform_consistency(
    uploads_playlist_id: str,
    subscribers: int,
    cutoff_utc: dt.datetime,
) -> dict | None:
    if not uploads_playlist_id.startswith("UU"):
        return None

    try:
        pl_data = yt_get_json(
            "playlistItems",
            {
                "key": YOUTUBE_API_KEY,
                "part": "contentDetails",
                "playlistId": VIDEOS_TAB_PREFIX + uploads_playlist_id[2:],
                "maxResults": 50,
            },
        )
    except HTTPError as err:
        if err.code == 404:  # "Videolar" sekmesi yok: yalnizca Shorts ya da canli yayin
            return None
        raise
    recent_ids = []
    upload_ids = []
    older_ids = []
    fresh_ids = set()
    fresh_since = cutoff_utc + dt.timedelta(days=RECENT_DAYS - FRESH_VIDEO_DAYS)
    year_ago = cutoff_utc + dt.timedelta(days=RECENT_DAYS - EARNING_WINDOW_DAYS)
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
        upload_ids.append(vid)
        if pub_dt >= cutoff_utc:
            recent_ids.append(vid)
        elif pub_dt >= year_ago:
            older_ids.append(vid)
        if pub_dt > fresh_since:
            fresh_ids.add(vid)

    if len(recent_ids) < MIN_RECENT_LONG_VIDEOS:
        return None

    long_videos = []
    recent_items = []
    gaming_count = 0
    for i in range(0, len(recent_ids), 50):
        chunk = recent_ids[i:i + 50]
        v_data = yt_get_json(
            "videos",
            {
                "key": YOUTUBE_API_KEY,
                "part": "snippet,statistics,contentDetails,topicDetails,player",
                "maxWidth": 1280,
                "id": ",".join(chunk),
            },
        )
        recent_items += v_data.get("items", [])
        for item in v_data.get("items", []):
            dur = parse_iso8601_duration(item.get("contentDetails", {}).get("duration", ""))
            if not MIN_LONGFORM_SEC <= dur <= MAX_LONGFORM_SEC or not is_horizontal(item):
                continue
            snippet = item.get("snippet", {})
            title = snippet.get("title", "")
            if is_gaming_video(item):
                gaming_count += 1
                continue
            if not is_english_video(snippet) or is_full_movie(title):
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

    # Agirlikli olarak oyun yayinlayan kanal, birkac baska videosu olsa da girmez
    if len(long_videos) < MIN_RECENT_LONG_VIDEOS or gaming_count > len(long_videos):
        return None

    # Yeni yuklenen video henuz izlenme toplamamistir, iyi kanali o gun eletmesin
    settled = [
        v for v in long_videos
        if v["video_id"] not in fresh_ids or v["views"] >= MIN_MEDIAN_RECENT_VIEWS
    ]
    if len(settled) >= MIN_RECENT_LONG_VIDEOS:
        long_videos = settled

    long_videos.sort(key=lambda x: x["views"], reverse=True)
    views_list = [x["views"] for x in long_videos]
    med_views = median_val(views_list)
    second_best = views_list[1]
    max_views = views_list[0]

    if med_views < MIN_MEDIAN_RECENT_VIEWS or second_best < MIN_SECOND_BEST_VIEWS:
        return None
    if second_best < min(max_views * MIN_SECOND_TO_BEST_RATIO, STRONG_SECOND_VIEWS):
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
        "likely_earning": is_likely_earning(subscribers, recent_items, older_ids),
        # Yuz kontrolune once sayilan videolar, yetmezse kanalin diger videolari girer
        "face_video_ids": list(
            dict.fromkeys([v["video_id"] for v in long_videos] + upload_ids)
        )[:FACE_CHECK_VIDEOS],
    }


def tracked_channel_ids(conn: sqlite3.Connection, today: str, hidden_ids: set[str]) -> list[str]:
    """Yakin zamanda listeye girmis kanallar. Sinir asilirsa once para kazanma
    sartlarini gecmeyenler, sonra son skoru en dusuk olanlar duser.

    hidden_ids: engellenen ve yuzlu kanallar. Hic gosterilmeyecekleri icin takip sinirinda yer tutmazlar.
    """
    since = (dt.date.fromisoformat(today) - dt.timedelta(days=TRACK_DAYS)).isoformat()
    rows = conn.execute(
        """
        SELECT channel_id FROM channel_snapshots
        WHERE id IN (
            SELECT MAX(id) FROM channel_snapshots WHERE run_date >= ? GROUP BY channel_id
        )
        ORDER BY likely_earning DESC, consistency_score DESC, id DESC
        """,
        (since,),
    ).fetchall()
    return [row[0] for row in rows if row[0] not in hidden_ids][:MAX_TRACKED]


def prune_snapshots(conn: sqlite3.Connection, today: str) -> None:
    """Veritabani her gun buyuyup GitHub'in 100 MB dosya sinirina dayanmasin.

    Gunluk kayitlar yalnizca buyume hesabi icin gerekir. Daha eskilerden her kanalin listeye
    ilk girdigi kayit ("ilk gorulme") ve son kaydi (takip) kalir.
    """
    oldest = (dt.date.fromisoformat(today) - dt.timedelta(days=GROWTH_WINDOW_DAYS)).isoformat()
    conn.execute(
        """
        DELETE FROM channel_snapshots
        WHERE run_date < ?
          AND id NOT IN (SELECT MAX(id) FROM channel_snapshots GROUP BY channel_id)
          AND id NOT IN (
              SELECT MIN(id) FROM channel_snapshots WHERE likely_earning = 1 GROUP BY channel_id
          )
        """,
        (oldest,),
    )


def previous_run_date(conn: sqlite3.Connection, today: str) -> str:
    row = conn.execute(
        "SELECT MAX(run_date) FROM channel_snapshots WHERE run_date < ?", (today,)
    ).fetchone()
    return row[0] or ""


def channel_history(
    conn: sqlite3.Connection, channel_id: str, subscribers: int, today: str
) -> dict:
    """Kanali onceki gunlerin kayitlariyla karsilastirir (bugunku kayitlar sayilmaz).

    Sartlari gecmedigi icin gosterilmeyen gunler "ilk gorulme" sayilmaz: kanal listeye ilk
    girdigi gun yenidir.
    """
    first_seen = conn.execute(
        "SELECT MIN(run_date) FROM channel_snapshots "
        "WHERE channel_id = ? AND run_date < ? AND likely_earning = 1",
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


def rank_key(row: dict) -> tuple:
    return (row["consistency_score"], row["median_30d_views"])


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


def write_latest_json(
    results: dict[str, list[dict]], pending: list[dict], not_earning: list[dict], today: str
) -> str:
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
        "yuz_bekleyen": pending,
        # Gosterilmez; uygulama, kullanicinin sakladigi kanallarin sayilarini buradan yeniler
        "gelir_bekleyen": not_earning,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return json_path


def send_gmail_report(
    results: dict[str, list[dict]],
    pending_count: int,
    csv_paths: list[str],
    today: str,
    warning: str = "",
) -> None:
    if not (GMAIL_SENDER and GMAIL_APP_PASSWORD and GMAIL_RECEIVER):
        print("Gmail secrets eksik, e-posta atlandi.")
        return

    lines = [
        f"YouTube Radar (Tutarli Global Faceless - <={MAX_SUBSCRIBERS // 1000}K Sub, 8-60dk, 30g >=2 uzun) - {today}",
        "",
    ]
    if warning:
        lines += [f"UYARI: {warning}", ""]
    if pending_count:
        lines += [
            f"{pending_count} kanalin yuz kontrolu suruyor. "
            "Yuzunu gostermeyenler kontrolden sonra listeye girer.",
            "",
        ]
    # Ilk 10'a giremeyen isaretli kanallar da gorunsun diye once ozet
    all_rows = [r for rows in results.values() for r in rows]
    for heading, key in (("HIZLI BÜYÜYEN KANALLAR", "is_growing"), ("YENİ KANALLAR", "is_new")):
        marked = {r["channel_id"]: r for r in all_rows if r[key]}
        ordered = sorted(marked.values(), key=rank_key, reverse=True)
        lines.append(f"*** {heading} ({len(marked)}) ***")
        for r in ordered[:MAX_SUMMARY_ROWS]:
            growth = f" | {r['growth_days']} günde +{r['subs_gained']} abone" if r["is_growing"] else ""
            lines.append(
                f"- {r['channel_title']} ({r['subscribers']} sub) | "
                f"Medyan:{r['median_30d_views']}{growth} -> {r['sample_url']}"
            )
        if len(ordered) > MAX_SUMMARY_ROWS:
            lines.append(f"... ve {len(ordered) - MAX_SUMMARY_ROWS} kanal daha (ekteki dosyalarda)")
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
    cutoff_30d = now - dt.timedelta(days=RECENT_DAYS)

    face_checker = FaceChecker()
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    blocked_ids = load_blocked_channel_ids()
    print(f"Engellenen kanal sayisi: {len(blocked_ids)}")
    decisions = load_face_decisions()
    hidden_ids = blocked_ids | {cid for cid, (has_face, _) in decisions.items() if has_face}
    last_run = previous_run_date(conn, today)

    searches = discovery_searches(now)
    candidate_cids, succeeded = run_searches(searches)
    tracked = set(tracked_channel_ids(conn, today, hidden_ids))
    warning = ""
    if not succeeded:
        # Gunluk arama siniri dolmussa bilinen kanallar yine de guncellenir
        if not tracked:
            raise RuntimeError("Hicbir arama yapilamadi; API anahtarini ve gunluk siniri kontrol et.")
        warning = "YouTube arama siniri doldu, bugun yeni kanal aranmadi; bilinen kanallar guncellendi."
        print(f"UYARI: {warning}")
    # Engel ve "yuzlu" karari hem aramadan gelenlere hem takiptekilere uygulanir
    profiles = fetch_channel_profiles(
        [cid for cid in candidate_cids + sorted(tracked) if cid not in hidden_ids]
    )
    small_cids = [
        cid for cid, p in profiles.items()
        if 0 <= p["subscribers"] <= MAX_SUBSCRIBERS
    ]
    # Takiptekiler sinira takilmaz, sinir yalnizca aramadan gelen yeni adaylar icindir
    tracked_cids = [cid for cid in small_cids if cid in tracked]
    # Sinir asilirsa buyukler dussun: radarin asil amaci kucuk kanallari bulmak
    search_cids = sorted(
        (cid for cid in small_cids if cid not in tracked),
        key=lambda cid: profiles[cid]["subscribers"],
    )
    micro_cids = tracked_cids + search_cids[:DISCOVERY_MAX_CHECKS]

    print(
        f"Arama: {succeeded}/{len(searches)}, Aday kanal: {len(profiles)}, "
        f"<={MAX_SUBSCRIBERS // 1000}K kontrol edilen: {len(micro_cids)} (takipteki: {len(tracked_cids)})"
    )

    rows = []
    pending = []
    not_earning = []
    face_dropped = 0
    failed_in_a_row = 0
    for position, cid in enumerate(micro_cids):
        prof = profiles[cid]
        try:
            metrics = evaluate_30d_longform_consistency(
                uploads_playlist_id=prof["uploads_playlist"],
                subscribers=prof["subscribers"],
                cutoff_utc=cutoff_30d,
            )
        except NETWORK_ERRORS as err:
            # Tek bir kanal butun raporu durdurmasin; 404: kanal videolarini kaldirmis
            print(f"Kanal atlandi ({describe_error(err)}): {prof['title']}")
            if isinstance(err, HTTPError) and err.code == 404:
                continue
            failed_in_a_row += 1
            if failed_in_a_row >= MAX_FAILED_CHANNELS:
                warning = (
                    f"YouTube yanit vermedi ({describe_error(err)}), rapor eksik: "
                    f"{len(micro_cids)} kanaldan {position + 1 - failed_in_a_row} tanesine bakildi."
                )
                print(f"UYARI: {warning}")
                break
            continue
        failed_in_a_row = 0
        if not metrics:
            continue

        face_video_ids = metrics.pop("face_video_ids")
        likely_earning = metrics.pop("likely_earning")
        decided = cid in decisions
        # Gosterilmeyecek kanalin yuzune, sartlari gecene kadar bakilmaz
        if likely_earning and not decided and face_checker.shows_host(
            face_video_ids, metrics["recent_30d_long_count"]
        ):
            face_dropped += 1
            print(f"Yuzunu gosteren kanal elendi: {prof['title']}")
            continue

        row = {
            "channel_id": cid,
            "channel_title": prof["title"],
            "subscribers": prof["subscribers"],
            **metrics,
            **channel_history(conn, cid, prof["subscribers"], today),
        }
        if not likely_earning:
            not_earning.append(row)
        elif decided:
            # Karari son calismada ya da sonrasinda verilen kanal e-postada ilk kez bugun gorunur
            if last_run and decisions[cid][1] >= last_run:
                row["is_new"] = True
            rows.append(row)
        else:
            pending.append({**row, "face_video_ids": face_video_ids})

        conn.execute(
            """
            INSERT INTO channel_snapshots (
                run_date, scope_key, channel_id, channel_title, subscribers,
                recent_30d_long_count, median_30d_views, second_best_30d_views,
                max_30d_views, consistency_score, pattern, sample_title, sample_url,
                likely_earning
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                today, DISCOVERY_SCOPE, cid, row["channel_title"], row["subscribers"],
                row["recent_30d_long_count"], row["median_30d_views"],
                row["second_best_30d_views"], row["max_30d_views"],
                row["consistency_score"], row["pattern"], row["sample_title"], row["sample_url"],
                int(likely_earning),
            ),
        )

    if not rows and not pending:
        # Bos rapor, dunku iyi raporun uzerine yazilmasin
        raise RuntimeError(warning or "Hicbir kanal kosullara uymadi; YouTube yanitlarini kontrol et.")

    prune_snapshots(conn, today)
    conn.commit()
    conn.execute("VACUUM")  # Silinen kayitlarin yerini dosyadan da bosaltir
    print(
        f"Listeye giren: {len(rows)}, yuz kontrolu bekleyen: {len(pending)}, "
        f"yuzu gorundugu icin elenen: {face_dropped}, "
        f"para kazanma sartlarini gecmeyen: {len(not_earning)}"
    )
    rows.sort(key=rank_key, reverse=True)
    pending.sort(key=rank_key, reverse=True)
    not_earning.sort(key=rank_key, reverse=True)
    results = {DISCOVERY_SCOPE: rows}
    csv_paths = [write_scope_csv(DISCOVERY_SCOPE, rows)]

    write_latest_json(results, pending, not_earning, today)
    conn.close()

    send_gmail_report(results, len(pending), csv_paths, today, warning)
    print(f"Tamamlandi ({today}).")


if __name__ == "__main__":
    main()
