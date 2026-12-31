import json, os
from urllib.request import urlopen
from urllib.error import HTTPError
K = os.environ["YOUTUBE_API_KEY"].strip()
IDS = "BpNg6wv73OA,EYwRVJGUoIk,dQw4w9WgXcQ,HnwIcy27flQ,RAm7MuXbkf4"
for parts in ("status", "snippet,contentDetails,topicDetails,paidProductPlacementDetails,localizations,recordingDetails"):
    try:
        for i in json.loads(urlopen(f"https://www.googleapis.com/youtube/v3/videos?part={parts}&id={IDS}&key={K}", timeout=30).read())["items"]:
            i.get("snippet", {}).pop("thumbnails", None); i.get("snippet", {}).pop("description", None); i.pop("localizations", None)
            print("SONUC", json.dumps(i, ensure_ascii=False)[:900])
    except HTTPError as e:
        print("SONUC HATA", parts, e.code, e.read().decode()[:300])
