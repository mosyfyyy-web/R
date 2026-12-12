"""One-off cleanup: re-scores the items this pipeline added to Raindrop (the 7 field collections)
with the strict 0-6 standard and moves everything below 5 to Raindrop's Trash (restorable).
Bookmarks you saved by hand elsewhere are never touched. Summary: state/cleanup_last.json."""
import os, json, time, requests
from pathlib import Path
from llm import ask
from news import parse_items, PROMPT, FIELDS

TOKEN = os.environ.get("RAINDROP_TOKEN", "").strip()
RD = "https://api.raindrop.io/rest/v1"
BATCH = 30


def api(method, path, payload=None):
    r = requests.request(method, RD + path, headers={"Authorization": f"Bearer {TOKEN}"}, json=payload, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Raindrop {r.status_code}: {r.text[:200]}")
    return r.json()


def main():
    cols = {c["title"]: c["_id"] for c in api("GET", "/collections").get("items", []) if c["title"] in FIELDS}
    items = []
    for title, cid in cols.items():
        page = 0
        while True:
            got = api("GET", f"/raindrops/{cid}?perpage=50&page={page}").get("items", [])
            items += [dict(x, _field=title) for x in got]
            if len(got) < 50:
                break
            page += 1
    status = {"checked": len(items), "kept": 0, "trashed": 0, "not_scored": 0, "trashed_titles": [], "errors": []}
    for s in range(0, len(items), BATCH):
        chunk = items[s:s + BATCH]
        lines = "\n".join(f"{i}. [{(x.get('tags') or ['','?'])[-1]}] {x.get('title','')[:120]} — {(x.get('excerpt') or '')[:300]}"
                          for i, x in enumerate(chunk))
        try:
            plan = {int(a["i"]): float(a.get("score", 0)) for a in parse_items(ask(PROMPT + lines, max_tokens=6000)) if "i" in a}
        except Exception as e:
            status["errors"].append(str(e)[:150]); status["not_scored"] += len(chunk); continue
        for i, x in enumerate(chunk):
            if i not in plan:           # no score returned: leave it alone
                status["not_scored"] += 1; continue
            if plan[i] >= 5:
                status["kept"] += 1; continue
            try:
                api("PUT", f"/raindrop/{x['_id']}", {"collection": {"$id": -99}})
                status["trashed"] += 1
                status["trashed_titles"].append(x.get("title", "")[:80])
                time.sleep(0.6)
            except Exception as e:
                status["errors"].append(str(e)[:150])
    Path("state").mkdir(exist_ok=True)
    Path("state/cleanup_last.json").write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in status.items() if k != "trashed_titles"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
