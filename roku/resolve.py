#!/usr/bin/env python3
"""Regenera app/data/catalog.json resolviendo cada título del content.json de
Kubo a un MP4 directo de archive.org (los 'details' no son reproducibles)."""
import json, pathlib, urllib.request, urllib.parse, concurrent.futures as cf

here = pathlib.Path(__file__).parent
src = json.load(open(pathlib.Path.home() / "kubo-app/content.json"))

def resolve(it):
    with urllib.request.urlopen(f"https://archive.org/metadata/{it['id']}", timeout=25) as r:
        d = json.load(r)
    mp4 = [f for f in d.get("files", []) if f["name"].lower().endswith(".mp4")]
    if mp4:
        mp4.sort(key=lambda f: int(f.get("size", 0) or 0), reverse=True)
        return {"id": it["id"], "title": it["title"], "poster": it.get("poster", ""),
                "video": "https://archive.org/download/%s/%s" % (it["id"], urllib.parse.quote(mp4[0]["name"]))}
    return None

with cf.ThreadPoolExecutor(8) as ex:
    items = [x for x in ex.map(resolve, src) if x]
json.dump({"title": "Kubo", "subtitle": "Cine libre en tu tele", "items": items},
          open(here / "app/data/catalog.json", "w"), ensure_ascii=False, indent=1)
print(f"{len(items)} títulos en el catálogo")
