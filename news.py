"""科学快讯与论文:每小时读取权威来源的 RSS(轻量,无新条目则直接结束)。
新条目交给 LLM 打分和分类:
  - 分数 >= 4  → 自动存入 Raindrop 对应分类收藏夹(带类型、来源标签和中文摘要)
  - 分数 6    → 同时推送到 Bark
首次运行(没有 state/news_seen.json)只入库 Raindrop,不推送 Bark。
运行结果写入 state/last_run.json,方便排查。"""
import re, json, os, datetime as dt, requests, xml.etree.ElementTree as ET
from pathlib import Path
from llm import ask, push_long

RTOKEN = os.environ.get("RAINDROP_TOKEN", "").strip()
UNPAYWALL_EMAIL = os.environ.get("UNPAYWALL_EMAIL", "news-bot@users.noreply.github.com")
FREE_SOURCES = {"NASA", "ESA", "arXiv astro-ph", "Science Advances", "Science 新闻"}
RD = "https://api.raindrop.io/rest/v1"
FIELDS = ["天文与航天", "物理与化学", "生命科学", "心理与神经", "地球与气候", "技术与工程", "其他"]
PER_SOURCE = 12
BATCH = 30

SOURCES = [
    ("NASA", "https://www.nasa.gov/rss/dyn/breaking_news.rss"),
    ("ESA", "https://www.esa.int/rssfeed/Our_Activities/Space_Science"),
    ("Science 新闻", "https://www.science.org/rss/news_current.xml"),
    ("Nature", "https://www.nature.com/nature.rss"),
    ("Nature Astronomy", "https://www.nature.com/natastron.rss"),
    ("Nature Human Behaviour", "https://www.nature.com/nathumbehav.rss"),
    ("Science Advances", "https://www.science.org/action/showFeed?type=etoc&feed=rss&jc=sciadv"),
    ("PNAS", "https://www.pnas.org/action/showFeed?type=etoc&feed=rss&jc=pnas"),
    ("arXiv astro-ph", "https://rss.arxiv.org/rss/astro-ph"),
]

PROMPT = """你是科学新闻与文献编辑。下列条目可能是新闻、期刊论文或预印本。对每条给出:
- score(0-6),标准严格,但要保留有意思的内容:
  6=极其重要且极其罕见(里程碑级,一年只有寥寥几次);
  5=非常重要(领域内公认的重要成果);
  4=很有意思、值得读(有新发现,普通读者也能看懂其意义,例如脑科学、心理、气候、天文方面的有趣新发现);
  3及以下=不收录(快讯、常规论文、增量研究、评论、宣传、旧闻)。预印本除非结论重要,否则不超过3分。
  每30条里大约有3到6条达到4分及以上。各领域(包括心理与神经、地球与气候)要同等对待,不要偏向天文。
- kind:"新闻"、"论文"、"综述"或"预印本"
- field:只能从这几个里选一个:天文与航天、物理与化学、生命科学、心理与神经、地球与气候、技术与工程、其他
- summary:中文2-3句,说明发生了什么或发现了什么、为什么重要。只依据给出的内容,不编造数据。
只输出 JSON 数组,元素 {"i":编号,"score":数字,"kind":"...","field":"...","summary":"..."},不要其他文字。

条目:
"""


def strip(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def fetch_rss(url):
    root = ET.fromstring(requests.get(url, timeout=30, headers={"User-Agent": "news-bot/1.0"}).content)
    out = []
    for el in root.iter():
        if el.tag.split("}")[-1] not in ("item", "entry"):
            continue
        g = lambda n: next((x for x in el if x.tag.split("}")[-1] == n), None)
        t, d, l = g("title"), g("description") or g("summary"), g("link")
        link = ((l.get("href") or l.text or "") if l is not None else "").strip()
        if t is not None and link:
            out.append({"title": strip(t.text), "link": link, "text": strip(d.text if d is not None else "")[:600]})
    return out[:PER_SOURCE]


def parse_items(txt):
    """容错解析:逐个对象提取,修复非法转义,坏掉的对象跳过,不让整批失败。"""
    txt = re.sub(r"\\(?![\"\\/bfnrtu])", r"\\\\", txt)
    out = []
    for m in re.finditer(r"\{[^{}]*\}", txt, re.S):
        try:
            out.append(json.loads(m.group(0), strict=False))
        except Exception:
            continue
    return out


def score(items, status):
    keep = []
    for start in range(0, len(items), BATCH):
        chunk = items[start:start + BATCH]
        lines = "\n".join(f"{i}. [{x['source']}] {x['title']} — {x['text'][:300]}" for i, x in enumerate(chunk))
        try:
            txt = ask(PROMPT + lines, max_tokens=6000)
            arr = parse_items(txt)
            if not arr:
                raise RuntimeError("无法解析评分结果")
            for a in arr:
                try:
                    i, s = int(a["i"]), float(a.get("score", 0))
                except Exception:
                    continue
                if s >= 4 and 0 <= i < len(chunk):
                    f = a.get("field") if a.get("field") in FIELDS else "其他"
                    keep.append(dict(chunk[i], score=s, kind=str(a.get("kind", "新闻")), field=f,
                                     summary=str(a.get("summary", ""))[:300]))
        except Exception as e:
            status.setdefault("llm_errors", []).append(str(e)[:200])
            print("[score] 失败:", e)
    return keep


def doi_of(link):
    m = re.search(r"nature\.com/articles/([A-Za-z0-9\-\.]+)", link)
    if m:
        return "10.1038/" + m.group(1)
    m = re.search(r"(10\.\d{4,9}/[^\s?#]+)", link)
    return m.group(1) if m else None


def access(k):
    """Return (tag, free_url). Free by source, else ask Unpaywall; unknown when it cannot tell."""
    if k["source"] in FREE_SOURCES or "/articles/d41586" in k["link"] or "arxiv.org" in k["link"]:
        return "可免费读", ""
    doi = doi_of(k["link"])
    if not doi:
        return "未知", ""
    try:
        r = requests.get(f"https://api.unpaywall.org/v2/{doi}", params={"email": UNPAYWALL_EMAIL}, timeout=15)
        if r.status_code == 200:
            d = r.json()
            if d.get("is_oa"):
                loc = d.get("best_oa_location") or {}
                return "可免费读", loc.get("url_for_pdf") or loc.get("url") or ""
            return "付费", ""
    except Exception:
        pass
    return "未知", ""


def rd(path, payload=None):
    h = {"Authorization": f"Bearer {RTOKEN}"}
    r = (requests.post(RD + path, headers=h, json=payload, timeout=60) if payload is not None
         else requests.get(RD + path, headers=h, timeout=60))
    if r.status_code >= 400:
        raise RuntimeError(f"Raindrop {r.status_code}: {r.text[:200]}")
    return r.json()


def to_raindrop(keep, status):
    if not RTOKEN:
        status["raindrop"] = "RAINDROP_TOKEN 未设置"
        return
    try:
        cols = {c["title"]: c["_id"] for c in rd("/collections").get("items", [])}
        for f in {k["field"] for k in keep}:
            if f not in cols:
                cols[f] = rd("/collection", {"title": f})["item"]["_id"]
        rd("/raindrops", {"items": [{
            "link": k["link"], "title": k["title"][:200],
            "excerpt": k["summary"] + (f"\n免费全文: {k['free_url']}" if k.get("free_url") else ""),
            "tags": [k["kind"], k["source"], k.get("access", "未知")], "collection": {"$id": cols[k["field"]]}} for k in keep]})
        status["raindrop"] = f"ok, 添加 {len(keep)} 条"
    except Exception as e:
        status["raindrop"] = f"失败: {e}"
        print("[raindrop]", e)


def main():
    p = Path("state/news_seen.json")
    first = not p.exists()
    seen = set() if first else set(json.loads(p.read_text(encoding="utf-8")))
    status = {"time": (dt.datetime.utcnow() + dt.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M"), "sources": {}}
    items, got = [], set()
    for name, url in SOURCES:
        try:
            rows = fetch_rss(url)
            status["sources"][name] = len(rows)
        except Exception as e:
            status["sources"][name] = f"失败: {str(e)[:80]}"
            continue
        for r in rows:
            if r["link"] not in seen and r["link"] not in got:
                got.add(r["link"])
                items.append(dict(r, source=name))
    status["new_items"] = len(items)
    Path("state").mkdir(exist_ok=True)

    keep = score(items, status) if items else []
    status["kept"] = len(keep)

    n0 = len(keep)
    for k in keep:
        k["access"], k["free_url"] = access(k)
    keep = [k for k in keep if not (k["access"] == "付费" and k["score"] < 5)]
    status["dropped_paywalled"] = n0 - len(keep)
    status["kept"] = len(keep)
    rd_ok = True
    if keep:
        to_raindrop(keep, status)
        rd_ok = str(status.get("raindrop", "")).startswith("ok")
    if keep and rd_ok:
        store = Path("state/news.json")
        hist = json.loads(store.read_text(encoding="utf-8")) if store.exists() else []
        hist = (hist + [{"time": status["time"], "source": k["source"], "kind": k["kind"], "access": k["access"], "field": k["field"],
                         "title": k["title"], "link": k["link"], "score": k["score"], "summary": k["summary"]}
                        for k in keep])[-500:]
        store.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
        push_items = [k for k in keep if k["score"] >= 6]
        if push_items and not first:
            body = "\n\n".join(f"【{k['kind']}·{k['source']}·{k['access']}】{k['title'][:100]}\n{k['summary']}\n{k['link']}" for k in push_items)
            push_long(f"科学快讯 {len(push_items)} 条", body, "", group="科学快讯")
            status["pushed"] = len(push_items)

    # 评分失败的批次不记入 seen,下次重试;其余全部记入
    if not status.get("llm_errors") and rd_ok:
        p.write_text(json.dumps(sorted(seen | got)[-5000:], ensure_ascii=False), encoding="utf-8")
    if items or status.get("llm_errors") or not rd_ok:
        Path("state/last_run.json").write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(status, ensure_ascii=False))


if __name__ == "__main__":
    main()
