"""Repair after the first cleanup: (1) put back hand-saved bookmarks that were wrongly trashed (anything without
this pipeline's tags), (2) re-score the trashed pipeline items with the looser standard and restore those >= 4.
Only touches items trashed in the cleanup window. Summary: state/restore_last.json."""
import os, json, time, requests
from pathlib import Path
from llm import ask
from news import parse_items, PROMPT, FIELDS, SOURCES

TOKEN = os.environ.get("RAINDROP_TOKEN", "").strip()
RD = "https://api.raindrop.io/rest/v1"
KINDS = {"新闻", "论文", "综述", "预印本"}
SRC = {n for n, _ in SOURCES}
SINCE = "2026-12-12T07:30"
BATCH = 30


def api(method, path, payload=None):
    r = requests.request(method, RD + path, headers={"Authorization": f"Bearer {TOKEN}"}, json=payload, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Raindrop {r.status_code}: {r.text[:200]}")
    return r.json()


def is_pipeline(x):
    t = set(x.get("tags") or [])
    return bool(t & KINDS) and bool(t & SRC)


def main():
    cols = {c["title"]: c["_id"] for c in api("GET", "/collections").get("items", [])}

    def cid(name):
        if name not in cols:
            cols[name] = api("POST", "/collection", {"title": name})["item"]["_id"]
        return cols[name]

    trash, page = [], 0
    while True:
        got = api("GET", f"/raindrops/-99?perpage=50&page={page}").get("items", [])
        trash += got
        if len(got) < 50:
            break
        page += 1
    window = [x for x in trash if str(x.get("lastUpdate", "")) >= SINCE]
    status = {"trash_total": len(trash), "in_window": len(window), "sample_keys": sorted(window[0].keys()) if window else [],
              "manual_restored": 0, "manual_titles": [], "pipeline_checked": 0, "pipeline_restored": 0,
              "by_field": {}, "errors": []}

    manual = [x for x in window if not is_pipeline(x)]
    pipe = [x for x in window if is_pipeline(x)]
    for x in manual:
        try:
            api("PUT", f"/raindrop/{x['_id']}", {"collection": {"$id": cid("其他")}})
            status["manual_restored"] += 1
            status["manual_titles"].append(x.get("title", "")[:70])
            time.sleep(0.6)
        except Exception as e:
            status["errors"].append(str(e)[:150])

    status["pipeline_checked"] = len(pipe)
    for s in range(0, len(pipe), BATCH):
        chunk = pipe[s:s + BATCH]
        lines = "\n".join(f"{i}. [{(x.get('tags') or ['', '?'])[-1]}] {x.get('title', '')[:120]} — {(x.get('excerpt') or '')[:300]}"
                          for i, x in enumerate(chunk))
        try:
            plan = {int(a["i"]): (float(a.get("score", 0)), a.get("field")) for a in parse_items(ask(PROMPT + lines, max_tokens=6000)) if "i" in a}
        except Exception as e:
            status["errors"].append(str(e)[:150]); continue
        for i, x in enumerate(chunk):
            sc, f = plan.get(i, (0, None))
            if sc < 4:
                continue
            f = f if f in FIELDS else "其他"
            try:
                api("PUT", f"/raindrop/{x['_id']}", {"collection": {"$id": cid(f)}})
                status["pipeline_restored"] += 1
                status["by_field"][f] = status["by_field"].get(f, 0) + 1
                time.sleep(0.6)
            except Exception as e:
                status["errors"].append(str(e)[:150])
    Path("state").mkdir(exist_ok=True)
    Path("state/restore_last.json").write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in status.items() if k != "manual_titles"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
