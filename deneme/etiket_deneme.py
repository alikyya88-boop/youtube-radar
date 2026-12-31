"""Gecici deneme: Apify aracinin yapay zeka etiketini dogru okuyup okumadigina bakar."""
import json, os, sys, time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

TOKEN = os.environ.get("APIFY_TOKEN", "").strip()
if not TOKEN:
    sys.exit("APIFY_TOKEN yok")
LABELLED = ["BpNg6wv73OA"]
UNLABELLED = ["dQw4w9WgXcQ"]
RADAR = []
_ = ["HnwIcy27flQ", "RAm7MuXbkf4", "oi4a22-12hY", "BcUiCWUMCQA", "ysk4xrBTCJI", "l5mluFbL4HQ",
         "DaLF9PBLNOQ", "mGwjlNl-KcE", "wdVrU0Buz8E", "L9jto_k2Hu4", "Cd7JOS6U8Tg", "C352SaJwBiM"]
ids = LABELLED + UNLABELLED + RADAR


def call(path, body=None):
    req = Request(f"https://api.apify.com/v2/{path}", method="POST" if body else "GET",
                  data=json.dumps(body).encode() if body else None,
                  headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        return json.loads(urlopen(req, timeout=60).read())
    except HTTPError as err:
        sys.exit(f"HTTP {err.code}: {err.read().decode()[:500]}")


me = call("users/me")["data"]
print("Plan:", me.get("plan", {}).get("id"))
run = call("acts/solutionssmart~fast-youtube-scraper/runs?maxTotalChargeUsd=0.05&timeout=600",
           {"startUrls": [{"url": f"https://www.youtube.com/watch?v={v}"} for v in ids],
            "maxResults": 1, "detailLevel": "deep"})["data"]
start = time.time()
while run["status"] in ("READY", "RUNNING") and time.time() - start < 700:
    time.sleep(5)
    run = call(f"actor-runs/{run['id']}")["data"]
print("Durum:", run["status"], run.get("statusMessage"), "sure:", round(time.time() - start), "sn")
print("Ucret:", run.get("usageTotalUsd"), run.get("chargedEventCounts"))
items = call(f"datasets/{run['defaultDatasetId']}/items")
print("Kayit:", len(items), json.dumps(items[:2], ensure_ascii=False)[:1500])
print("HATALAR:", json.dumps(call(f"key-value-stores/{run['defaultKeyValueStoreId']}/records/ERRORS"), ensure_ascii=False)[:3000])
log = urlopen(Request(f"https://api.apify.com/v2/actor-runs/{run['id']}/log", headers={"Authorization": f"Bearer {TOKEN}"}), timeout=60).read().decode()
print("ARAC GUNLUGU:\n" + log[-5000:])
found = {i.get("id"): i for i in items}
for v in ids:
    i = found.get(v)
    group = "ETIKETLI" if v in LABELLED else "ETIKETSIZ" if v in UNLABELLED else "RADAR"
    print(group, v, "YOK" if not i else [i.get(k) for k in ("aiLabel", "aiLabelText", "aiLabelChecked", "channelName")])
