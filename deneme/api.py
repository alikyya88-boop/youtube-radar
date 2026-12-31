import collections, json, os, re
from urllib.request import urlopen
K = os.environ["YOUTUBE_API_KEY"].strip()
r = json.load(open("reports/latest.json"))
rows = [x for s in r["scopes"].values() for x in s] + r["yuz_bekleyen"] + r["gelir_bekleyen"]
ids = ["BpNg6wv73OA", "EYwRVJGUoIk"] + [re.search(r"v=([\w-]{11})", x["sample_url"])[1] for x in rows]
ids = list(dict.fromkeys(ids))
keys, vals, n = collections.Counter(), collections.Counter(), 0
for i in range(0, len(ids), 50):
    for v in json.loads(urlopen(f"https://www.googleapis.com/youtube/v3/videos?part=status&id={','.join(ids[i:i+50])}&key={K}", timeout=30).read())["items"]:
        n += 1
        keys.update(v["status"].keys()); vals[str(v["status"].get("containsSyntheticMedia"))] += 1
        if "containsSyntheticMedia" in v["status"]: print("SONUC VAR", v["id"], v["status"]["containsSyntheticMedia"])
print("SONUC", n, dict(vals)); print("SONUC", dict(keys))
