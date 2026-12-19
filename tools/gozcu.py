#!/usr/bin/env python3
"""gozcu: feed collection, claim ledger and report validation (stdlib only).

See docs/design.md for the contract. All commands print JSON on success
(`ledger context` prints markdown). Exit codes: 0 ok, 1 validation failure,
2 usage or environment error.
"""
import argparse
import codecs
import concurrent.futures
import datetime as dt
import email.utils
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

USER_AGENT = "gozcu/0.1 (+https://github.com/gokhandiker/gozcu)"
DEFAULTS_DIR = Path(__file__).resolve().parent.parent / "defaults"
DEFAULT_CONFIG = {
    "language": "en",
    "default_lookback_days": 30,
    "max_researchers": 5,
    "feed_timeout_seconds": 10,
    "max_candidates_per_topic": 40,
}
CONTEXT_LIMIT = 50
UNMATCHED_CAP = 60
FEED_DEADLINE = 90          # seconds for the whole feeds run
FEED_MAX_BYTES = 5_000_000
FEED_WORKERS = 8
RUN_ID_RE = re.compile(r"^[0-9a-z][0-9a-z-]*$")
TOPIC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PRIVATE_RE = re.compile(r"^\s*(?:[-*+]\s+)?private:\s*(.+)", re.IGNORECASE)
LABELS = ("company", "vendor", "independent", "unverified")
RELATIONS = ("new", "updates", "disputes")
REQUIRED_FIELDS = ("topic", "company", "claim", "url", "label")

HEADINGS = {
    ("scan", "en"): ["Summary", "New developments", "Changed or invalidated claims",
                     "What it means for you", "Watch list", "Sources"],
    ("scan", "tr"): ["Özet", "Yeni gelişmeler", "Değişen ya da geçersizleşen iddialar",
                     "Senin için ne anlama geliyor", "İzlenecekler", "Kaynaklar"],
    ("deep", "en"): ["Summary", "Findings", "What it means for you", "Open questions", "Sources"],
    ("deep", "tr"): ["Özet", "Bulgular", "Senin için ne anlama geliyor", "Açık sorular", "Kaynaklar"],
}
TAGS = {
    "en": ["[company claim]", "[vendor claim]", "[independent]", "[unverified]"],
    "tr": ["[şirket beyanı]", "[satıcı beyanı]", "[bağımsız]", "[doğrulanmamış]"],
}
NONE_LINE = {"en": "None.", "tr": "Yok."}


class GozcuError(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- helpers

def home():
    return Path(os.environ.get("GOZCU_HOME") or Path.home() / ".gozcu")


def today():
    # GOZCU_TODAY exists so tests are deterministic.
    env = os.environ.get("GOZCU_TODAY")
    return dt.date.fromisoformat(env) if env else dt.date.today()


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_json(path, obj):
    write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def read_json(path, what):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise GozcuError(f"{what} not found at {path}; run `init` first")
    except json.JSONDecodeError as e:
        raise GozcuError(f"{what} at {path} is not valid JSON: {e}")


def require_home():
    if not home().is_dir():
        raise GozcuError(f"data home {home()} does not exist; run `init` first")


def load_config():
    require_home()
    cfg = dict(DEFAULT_CONFIG)
    p = home() / "config.json"
    if p.exists():
        cfg.update(read_json(p, "config"))
    return cfg


def load_state():
    p = home() / "state.json"
    if not p.exists():
        return {"last_scan": None, "runs": []}
    return read_json(p, "state")


def valid_date(s):
    if not isinstance(s, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return False
    try:
        dt.date.fromisoformat(s)
    except ValueError:
        return False
    return True


def norm_url(url):
    url = url.strip().rstrip(".,;")
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))


def claim_id(url, company, figure, claim):
    key = norm_url(url) + "|" + company.lower() + "|" + (figure or claim).lower()
    return "c-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]


def check_run_id(run_id):
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
        raise GozcuError(f"invalid run id '{run_id}'; use lowercase letters, digits and '-'")
    return run_id


def load_run(run_id):
    check_run_id(run_id)
    require_home()
    run_dir = home() / "runs" / run_id
    if not (run_dir / "run.json").is_file():
        raise GozcuError(f"run {run_id} not found under {home() / 'runs'}")
    return read_json(run_dir / "run.json", "run.json"), run_dir


# ---------------------------------------------------------------- ledger io

def read_ledger():
    p = home() / "ledger.jsonl"
    out = []
    if p.exists():
        for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as e:
                    raise GozcuError(f"ledger.jsonl:{n} is not valid JSON: {e}")
    return out


def write_ledger(entries):
    write_text(home() / "ledger.jsonl",
               "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))


def active_claims(topic):
    items = [c for c in read_ledger() if c.get("topic") == topic and c.get("status") == "active"]
    items.sort(key=lambda c: (c.get("published") or "", c.get("found") or ""), reverse=True)
    return items


def format_claims(claims):
    if not claims:
        return "- (no known claims)\n"
    return "".join(
        f"- [{c['label']}] {c['company']}: {c['claim']} "
        f"({c['url']}, {c.get('published') or 'n/a'}) {c['id']}\n" for c in claims)


# ---------------------------------------------------------------- init / config

def cmd_init(args):
    h = home()
    created, missing = [], []
    for d in (h, h / "runs", h / "reports"):
        if not d.is_dir():
            d.mkdir(parents=True)
            created.append(str(h) if d == h else d.name + "/")
    for src, dst in (("config.json", "config.json"), ("topics.json", "topics.json"),
                     ("sources.json", "sources.json"), ("profile.example.md", "profile.md")):
        if (h / dst).exists():
            continue
        if not (DEFAULTS_DIR / src).is_file():
            missing.append(src)
            continue
        shutil.copyfile(DEFAULTS_DIR / src, h / dst)
        created.append(dst)
    if not (h / "ledger.jsonl").exists():
        (h / "ledger.jsonl").write_text("", encoding="utf-8")
        created.append("ledger.jsonl")
    if not (h / "state.json").exists():
        write_json(h / "state.json", {"last_scan": None, "runs": []})
        created.append("state.json")
    emit({"home": str(h), "created": created, "missing_defaults": missing})
    return 0


def coerce_config(key, value):
    if key not in DEFAULT_CONFIG:
        raise GozcuError(f"unknown config key '{key}'; valid keys: {', '.join(DEFAULT_CONFIG)}", 1)
    if key == "language":
        if value not in ("en", "tr"):
            raise GozcuError("language must be 'en' or 'tr'", 1)
        return value
    try:
        n = int(value)
    except ValueError:
        raise GozcuError(f"{key} must be an integer", 1)
    if n < 1:
        raise GozcuError(f"{key} must be at least 1", 1)
    return n


def cmd_config(args):
    cfg = load_config()
    if args.action == "get":
        if args.key is None:
            emit(cfg)
        elif args.key in cfg:
            emit(cfg[args.key])
        else:
            raise GozcuError(f"unknown config key '{args.key}'", 1)
    else:
        if args.key is None or args.value is None:
            raise GozcuError("config set needs a key and a value")
        cfg[args.key] = coerce_config(args.key, args.value)
        write_json(home() / "config.json", cfg)
        emit(cfg)
    return 0


# ---------------------------------------------------------------- run-open

def slugify(text, limit=40):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")
    return s or "question"


def scan_since(state, selected, lookback_start):
    """Earliest per-topic last-scan date over the selected topics."""
    per_topic = state.get("topic_last_scan") or {}
    last = state.get("last_scan")
    dates = []
    for tid in selected:
        cands = [d for d in (per_topic.get(tid), last) if d]
        dates.append(dt.date.fromisoformat(max(cands)) if cands else lookback_start)
    return min(dates) if dates else lookback_start


def cmd_run_open(args):
    cfg = load_config()
    state = load_state()
    topics = read_json(home() / "topics.json", "topics.json")
    topic_ids = [t["id"] for t in topics]
    t = today()
    if args.days is not None and args.days < 1:
        raise GozcuError("--days must be at least 1")
    lookback = args.days or cfg["default_lookback_days"]
    lookback_start = t - dt.timedelta(days=lookback)
    selected = list(args.topic or (topic_ids if args.mode == "scan" else []))
    for tid in selected:
        if not TOPIC_ID_RE.match(tid):
            raise GozcuError(f"invalid topic id '{tid}'; use lowercase letters, digits and '-'")
        if tid not in topic_ids:
            raise GozcuError(f"unknown topic '{tid}'; known: {', '.join(topic_ids)}")
    question = args.question
    if args.question_file:
        try:
            question = Path(args.question_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as e:
            raise GozcuError(f"cannot read question file {args.question_file}: {e}")
        if not question:
            raise GozcuError("question file is empty")
    if args.mode == "scan" and args.days is None:
        since = scan_since(state, selected, t - dt.timedelta(days=cfg["default_lookback_days"]))
    else:
        since = lookback_start
    if args.mode == "deep":
        if not question:
            raise GozcuError("deep mode needs --question or --question-file")
        base = f"{t.isoformat()}-deep-{slugify(question)}"
    else:
        base = f"{t.isoformat()}-scan"
    run_id, n = base, 2
    while (home() / "runs" / run_id).exists():
        run_id = f"{base}-{n}"
        n += 1
    run_dir = home() / "runs" / run_id
    for sub in ("notes", "claims", "context"):
        (run_dir / sub).mkdir(parents=True)
    partial = args.mode == "scan" and set(selected) != set(topic_ids)
    run = {"run_id": run_id, "mode": args.mode, "since": since.isoformat(),
           "until": t.isoformat(), "days": args.days, "topics": selected,
           "question": question, "language": cfg["language"],
           "partial": partial, "days_override": args.days is not None}
    write_json(run_dir / "run.json", run)
    for tid in selected:
        write_text(run_dir / "context" / f"{tid}.md", format_claims(active_claims(tid)[:CONTEXT_LIMIT]))
    emit({**run, "home": str(home().resolve()), "run_dir": str(run_dir),
          "notes_dir": str(run_dir / "notes"), "claims_dir": str(run_dir / "claims"),
          "context_dir": str(run_dir / "context"), "candidates_dir": str(run_dir / "candidates"),
          "report_path": str(run_dir / "report.md")})
    return 0


# ---------------------------------------------------------------- feeds

class FeedError(Exception):
    """A feed problem whose message is reported as-is."""


def fetch(url, timeout):
    scheme = urlsplit(url).scheme.lower()
    if scheme not in ("http", "https") and not (
            scheme == "file" and os.environ.get("GOZCU_ALLOW_FILE_URLS") == "1"):
        raise FeedError(f"unsupported URL scheme '{scheme}'")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(FEED_MAX_BYTES + 1)
    if len(data) > FEED_MAX_BYTES:
        raise FeedError("too large")
    return data


def parse_date(s):
    """RFC 822 or ISO 8601 -> date (UTC), or None."""
    s = (s or "").strip()
    if not s:
        return None
    d = None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        pass
    if d is None:
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            m = re.match(r"\d{4}-\d{2}-\d{2}", s)
            if m and valid_date(m.group()):
                return dt.date.fromisoformat(m.group())
            return None
    if d.tzinfo is not None:
        d = d.astimezone(dt.timezone.utc)
    return d.date()


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _text(el):
    return "".join(el.itertext()).strip() if el is not None else ""


def decode_feed(data):
    """Decode feed bytes using the BOM or the XML declaration (utf-8 fallback)."""
    if data.startswith(codecs.BOM_UTF8):
        enc = "utf-8-sig"
    elif data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        enc = "utf-32"
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        enc = "utf-16"
    elif data[:4] == b"<\x00\x00\x00":
        enc = "utf-32-le"
    elif data[:4] == b"\x00\x00\x00<":
        enc = "utf-32-be"
    elif data[:2] == b"<\x00":
        enc = "utf-16-le"
    elif data[:2] == b"\x00<":
        enc = "utf-16-be"
    else:
        enc = "utf-8"
        m = re.match(rb"\s*<\?xml[^>]*?encoding=[\"']([A-Za-z0-9._-]+)", data[:200])
        if m:
            try:
                enc = codecs.lookup(m.group(1).decode("ascii")).name
            except LookupError:
                pass
    return data.decode(enc, errors="replace")


def parse_feed(data):
    """Parse RSS 2.0 / RSS 1.0 / Atom bytes into [{title,url,published,summary}]."""
    if re.search(r"<!(?:DOCTYPE|ENTITY)", decode_feed(data), re.IGNORECASE) or \
            re.search(rb"<!(?:DOCTYPE|ENTITY)", data.replace(b"\x00", b""), re.IGNORECASE):
        raise FeedError("feed contains a DOCTYPE or ENTITY declaration; refusing to parse")
    root = ET.fromstring(data)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        fields = {}
        link = ""
        for ch in el:
            name = _local(ch.tag)
            if name == "link":
                href = ch.get("href")
                if href:
                    if ch.get("rel") in (None, "alternate") and not link:
                        link = href.strip()
                elif _text(ch) and not link:
                    link = _text(ch)
            elif name in ("pubDate", "published", "updated", "date", "issued"):
                if name == "published" or "date" not in fields:
                    fields["date"] = _text(ch)
            elif name in ("description", "summary", "content", "encoded"):
                fields.setdefault("summary", _text(ch))
            elif name == "title":
                fields["title"] = _text(ch)
        summary = re.sub(r"<[^>]+>", " ", fields.get("summary", ""))
        items.append({"title": re.sub(r"\s+", " ", fields.get("title", "")).strip(),
                      "url": link, "published": parse_date(fields.get("date")),
                      "summary": re.sub(r"\s+", " ", summary).strip()})
    return items


def clean_cell(text):
    return re.sub(r"\s+", " ", (text or "").replace("|", " ")).strip()


def candidate_lines(items, cap, suffix=None):
    lines = []
    for it in items[:cap]:
        line = f"- {it['published']} | {it['source']} | {clean_cell(it['title'])} | {it['url'].replace('|', '%7C')}"
        if suffix:
            line += suffix(it)
        lines.append(line)
    return lines


def write_candidate_file(path, name, items, cap, suffix=None):
    items = sorted(items, key=lambda i: i["published"], reverse=True)
    shown = min(len(items), cap)
    head = f"# {name} \u2014 {len(items)} items (showing {shown})"
    write_text(path, "\n".join([head] + candidate_lines(items, cap, suffix)) + "\n")


def collect_feeds(sources, timeout):
    """Fetch and parse feeds in parallel. Returns {source_id: entries | Exception}."""
    results = {}
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=FEED_WORKERS)
    futs = {ex.submit(lambda u: parse_feed(fetch(u, timeout)), s["feed_url"]): s for s in sources}
    done, pending = concurrent.futures.wait(futs, timeout=FEED_DEADLINE)
    ex.shutdown(wait=False, cancel_futures=True)
    for f, s in futs.items():
        if f in done:
            try:
                results[s["id"]] = f.result()
            except Exception as e:  # network, XML and decode errors are all non-fatal
                results[s["id"]] = e
        else:
            results[s["id"]] = FeedError("deadline")
    return results


def cmd_feeds(args):
    cfg = load_config()
    run, run_dir = load_run(args.run)
    since = dt.date.fromisoformat(run["since"])
    until = dt.date.fromisoformat(run["until"])
    sources = read_json(home() / "sources.json", "sources.json")
    topics = read_json(home() / "topics.json", "topics.json")
    patterns = []
    for t in topics:
        ks = [k.lower() for k in t.get("keywords", []) if k and k.strip()]
        if ks:
            patterns.append((t["id"], re.compile(
                "|".join(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])" for k in ks))))
    feed_sources = [s for s in sources if s.get("feed_url")]
    results = collect_feeds(feed_sources, cfg["feed_timeout_seconds"])
    by_url, failed = {}, []
    undated = fetched = 0
    for src in feed_sources:
        res = results[src["id"]]
        if isinstance(res, Exception):
            msg = str(res) if isinstance(res, FeedError) else f"{type(res).__name__}: {res}"
            failed.append({"source": src["id"], "error": msg})
            continue
        fetched += 1
        for e in res:
            if e["published"] is None:
                undated += 1
                continue
            if not (since <= e["published"] <= until) or not e["url"]:
                continue
            hay = (e["title"] + " " + e["summary"]).lower()
            tids = [tid for tid, pat in patterns if pat.search(hay)]
            if src.get("topical"):
                tids += [x for x in src.get("topics", []) if x not in tids]
            it = by_url.get(e["url"])
            if it is None:
                it = by_url[e["url"]] = {"source": src["id"], "title": e["title"], "url": e["url"],
                                         "published": e["published"].isoformat(),
                                         "topics": [], "hint_topics": []}
            for x in tids:
                if x not in it["topics"]:
                    it["topics"].append(x)
            for x in src.get("topics", []):
                if x not in it["hint_topics"]:
                    it["hint_topics"].append(x)
    items, unmatched = [], []
    for it in by_url.values():
        hint = it.pop("hint_topics")
        if it["topics"]:
            items.append(it)
        else:
            unmatched.append({**it, "hint_topics": hint})
    write_json(run_dir / "candidates.json", {"items": items, "unmatched": unmatched, "failed": failed})

    cdir = run_dir / "candidates"
    shutil.rmtree(cdir, ignore_errors=True)
    cdir.mkdir(parents=True)
    cap = cfg["max_candidates_per_topic"]
    per_topic = {}
    for tid in run["topics"]:
        mine = [i for i in items if tid in i["topics"]]
        per_topic[tid] = len(mine)
        write_candidate_file(cdir / f"{tid}.md", tid, mine, cap)
    write_candidate_file(cdir / "unmatched.md", "unmatched", unmatched, UNMATCHED_CAP,
                         lambda i: " | hint: " + ",".join(i["hint_topics"]))
    if not run["topics"]:
        write_candidate_file(cdir / "all.md", "all", items + unmatched, UNMATCHED_CAP)
    emit({"run_id": args.run, "sources_fetched": fetched, "items": len(items) + len(unmatched),
          "matched": len(items), "unmatched": len(unmatched), "per_topic": per_topic,
          "undated": undated, "failed": len(failed), "failed_sources": [f["source"] for f in failed],
          "candidates_path": str(run_dir / "candidates.json"), "candidates_dir": str(cdir)})
    return 0


# ---------------------------------------------------------------- ledger

def validate_claim(obj):
    """Return an error string or None. Only checks shape; the caller handles ids."""
    if not isinstance(obj, dict):
        return "line is not a JSON object"
    errs = []
    for f in REQUIRED_FIELDS:
        if not isinstance(obj.get(f), str) or not obj[f].strip():
            errs.append(f"missing or empty '{f}'")
    if isinstance(obj.get("url"), str) and obj["url"].strip() and not re.match(r"https?://\S+$", obj["url"].strip()):
        errs.append("url must be http(s)")
    if isinstance(obj.get("label"), str) and obj["label"] not in LABELS:
        errs.append(f"label must be one of {', '.join(LABELS)}")
    pub = obj.get("published")
    if pub is not None and not valid_date(pub):
        errs.append("published must be YYYY-MM-DD or null")
    fig = obj.get("figure")
    if fig is not None and not isinstance(fig, str):
        errs.append("figure must be a string or null")
    rel = obj.get("relation", "new")
    if rel not in RELATIONS:
        errs.append(f"relation must be one of {', '.join(RELATIONS)}")
    sup = obj.get("supersedes")
    if sup is not None and not isinstance(sup, str):
        errs.append("supersedes must be a claim id or null")
    if rel in ("updates", "disputes") and not sup:
        errs.append(f"relation '{rel}' needs 'supersedes'")
    return "; ".join(errs) or None


def merge_files(paths, run_id):
    ledger = read_ledger()
    by_id = {c["id"]: c for c in ledger}
    result = {"added": 0, "duplicates": 0, "superseded": 0, "disputed": 0,
              "added_ids": [], "superseded_ids": [], "disputed_ids": [], "invalid": []}
    changed = False
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            result["invalid"].append({"file": str(path), "line": 0, "error": f"cannot read file: {e}"})
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            where = {"file": str(path), "line": n}
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError) as e:
                msg = getattr(e, "msg", None) or str(e)
                result["invalid"].append({**where, "error": f"invalid JSON: {msg}"})
                continue
            err = validate_claim(obj)
            if err:
                result["invalid"].append({**where, "error": err})
                continue
            figure = obj.get("figure")
            cid = claim_id(obj["url"], obj["company"], figure, obj["claim"])
            if cid in by_id:
                result["duplicates"] += 1
                continue
            sup = obj.get("supersedes")
            if sup and sup not in by_id:
                result["invalid"].append({**where, "error": f"supersedes unknown claim id {sup}"})
                continue
            entry = {"id": cid, "topic": obj["topic"], "company": obj["company"],
                     "claim": obj["claim"], "figure": figure, "url": obj["url"].strip(),
                     "label": obj["label"], "published": obj.get("published"),
                     "found": today().isoformat(), "status": "active",
                     "supersedes": sup or None, "run": run_id}
            if sup:
                new_status = "disputed" if obj.get("relation") == "disputes" else "superseded"
                by_id[sup]["status"] = new_status
                result[new_status] += 1
                result[new_status + "_ids"].append(sup)
            ledger.append(entry)
            by_id[cid] = entry
            result["added"] += 1
            result["added_ids"].append(cid)
            changed = True
    if changed:
        write_ledger(ledger)
    return result


def finish_merge(result):
    emit(result)
    if result["invalid"]:
        print(f"error: {len(result['invalid'])} invalid claim line(s); valid lines were merged",
              file=sys.stderr)
        return 1
    return 0


def format_show_line(c):
    fig = f" ({c['figure']})" if c.get("figure") else ""
    return (f"- {c['id']} [{c['label']}] {c['company']}: {c['claim']}{fig} \u2014 "
            f"{c['url']} ({c.get('published') or 'n/a'}) {{{c.get('status')}}}\n")


def show_run(run_id):
    ledger = read_ledger()
    mine = [c for c in ledger if c.get("run") == run_id]
    by_id = {c["id"]: c for c in ledger if "id" in c}
    older, seen = [], set()
    for c in mine:
        sid = c.get("supersedes")
        if sid and sid in by_id and sid not in seen:
            seen.add(sid)
            older.append(by_id[sid])
    out = f"## Claims in run {run_id}\n" + ("".join(format_show_line(c) for c in mine) or "- (none)\n")
    out += "\n## Older claims they supersede or dispute\n"
    out += "".join(format_show_line(c) for c in older) or "- (none)\n"
    return out


def cmd_ledger(args):
    require_home()
    if getattr(args, "run", None) is not None:
        check_run_id(args.run)
    if args.action == "show":
        sys.stdout.write(show_run(args.run))
        return 0
    if args.action == "context":
        claims = active_claims(args.topic)
        sys.stdout.write(format_claims(claims[:args.limit] if args.limit else claims))
        return 0
    if args.action == "merge":
        _, run_dir = load_run(args.run)
        return finish_merge(merge_files(sorted((run_dir / "claims").glob("*.jsonl")), args.run))
    if not Path(args.file).is_file():
        raise GozcuError(f"file {args.file} not found")
    return finish_merge(merge_files([args.file], args.run))


# ---------------------------------------------------------------- check

BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def strip_noise(text):
    t = re.sub(r"\]\([^)]*\)", "]", text)             # link targets
    t = re.sub(r"<?https?://[^\s)>\]]+>?", " ", t)     # bare URLs
    t = re.sub(r"`[^`]*`", " ", t)
    t = re.sub(r"\bc-[0-9a-f]{8}\b", " ", t)           # ledger ids
    t = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", t)       # ISO dates
    t = re.sub(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b", " ", t)
    t = re.sub(r"\bv\d+(?:\.\d+)*\b", " ", t)          # v2, v1.2
    t = re.sub(r"\b\d+(?:\.\d+){2,}\b", " ", t)        # 1.2.3 versions
    return t


FIG_PCT = re.compile(r"\d\s?[%×]|%\s?\d|\dx(?![A-Za-z0-9])")
FIG_NUM = re.compile(r"(?<![\w.])\d{2,}(?:[.,]\d+)*")


def has_figure(text):
    """True if text contains a figure.

    A figure is: a digit followed by % or x-sign, `%` followed by a digit
    (Turkish style), a digit directly followed by `x` (3x), or a number of 2+
    digits. Ignored: years 1990-2099, ISO and dd.mm.yyyy dates, URLs and link
    targets, inline code, ledger ids, versions (v2, 1.2.3) and digits glued to
    letters (H100, GPT-4o). A bare decimal such as 10.5 is a figure; a
    one-digit version like 3.5 is not unless followed by %/x.
    """
    t = strip_noise(text)
    if FIG_PCT.search(t):
        return True
    for m in FIG_NUM.finditer(t):
        if not re.fullmatch(r"(?:199\d|20\d\d)", m.group()):
            return True
    return False


def split_blocks(lines, first_no):
    """Group lines into paragraph / list item / table row blocks of (lineno, text)."""
    blocks, cur, in_code = [], None, False
    for i, raw in enumerate(lines):
        no = first_no + i
        s = raw.strip()
        if s.startswith("```"):
            in_code = not in_code
            cur = None
            continue
        if in_code or not s or s.startswith("#"):
            cur = None
            continue
        text = BULLET.sub("", raw).lstrip("> ").strip()
        if BULLET.match(raw) or s.startswith("|"):
            cur = [(no, text)]
            blocks.append(cur)
        elif cur is not None:
            cur.append((no, text))
        else:
            cur = [(no, text)]
            blocks.append(cur)
    return blocks


def run_check(args):
    run, run_dir = load_run(args.run)
    mode, lang = run["mode"], run.get("language", "en")
    problems = []

    def add(rule, line, msg):
        problems.append({"rule": rule, "line": line, "message": msg})

    report = run_dir / "report.md"
    if not report.is_file():
        add(1, None, f"report not found at {report}")
        return problems
    lines = report.read_text(encoding="utf-8", errors="replace").splitlines()
    required = HEADINGS[(mode, lang)]
    tags = TAGS[lang]

    # Rule 1
    first = next(((i + 1, l) for i, l in enumerate(lines) if l.strip()), None)
    if first is None or not first[1].startswith("# "):
        add(1, first[0] if first else 1, "report must start with a '# ' title")
    heads = [(l[3:].strip(), i) for i, l in enumerate(lines) if l.startswith("## ")]
    pos = {}
    for title, i in heads:
        pos.setdefault(title, i)
    last = -1
    for h in required:
        if h not in pos:
            add(1, None, f"missing heading '## {h}'")
        elif pos[h] < last:
            add(1, pos[h] + 1, f"heading '## {h}' is out of order")
        else:
            last = pos[h]
    sources_span = None
    if required[-1] in pos:
        start = pos[required[-1]] + 1
        end = next((i for _, i in heads if i >= start), len(lines))
        sources_span = (start, end)

    def in_sources(i):
        return sources_span is not None and (sources_span[0] - 1) <= i < sources_span[1]

    # Rule 2: split non-Sources lines into contiguous segments, then blocks.
    segments, seg, prev = [], [], None
    for i, l in enumerate(lines):
        if in_sources(i):
            continue
        if prev is not None and i != prev + 1:
            segments.append(seg)
            seg = []
        seg.append((i, l))
        prev = i
    segments.append(seg)
    for seg in segments:
        if not seg:
            continue
        for block in split_blocks([l for _, l in seg], seg[0][0] + 1):
            fig_line = next((no for no, t in block if has_figure(t)), None)
            if fig_line is None:
                continue
            joined = " ".join(t for _, t in block)
            if "](http" not in joined:
                add(2, fig_line, "figure without a source link")
            if not any(tag in joined for tag in tags):
                add(2, fig_line, f"figure without a source label tag (expected one of {', '.join(tags)})")

    # Rule 3
    allowed = {norm_url(c["url"]) for c in read_ledger() if c.get("url")}
    for f in sorted((run_dir / "claims").glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                u = json.loads(line).get("url")
            except (ValueError, RecursionError, AttributeError):
                continue
            if isinstance(u, str):
                allowed.add(norm_url(u))
    cand = run_dir / "candidates.json"
    if cand.is_file():
        try:
            cdata = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
            for key in ("items", "unmatched"):
                for it in cdata.get(key, []):
                    allowed.add(norm_url(it["url"]))
        except (ValueError, RecursionError, AttributeError, KeyError, TypeError):
            add(3, None, "candidates.json is unreadable or malformed")
    if sources_span:
        for l in lines[sources_span[0]:sources_span[1]]:
            allowed.update(norm_url(u) for u in re.findall(r"https?://[^\s)>\]]+", l))
    for i, l in enumerate(lines):
        if in_sources(i):
            continue
        for u in re.findall(r"\]\(\s*(https?://[^)\s]+)", l) + re.findall(r"<(https?://[^>\s]+)>", l):
            if norm_url(u) not in allowed:
                add(3, i + 1, f"link not in ledger, claims, candidates or Sources: {u}")

    # Rule 4
    if mode == "scan" and required[2] in pos:
        start = pos[required[2]] + 1
        end = next((i for _, i in heads if i >= start), len(lines))
        content = [l.strip() for l in lines[start:end] if l.strip()]
        ids = set(re.findall(r"\bc-[0-9a-f]{8}\b", "\n".join(content)))
        ledger = read_ledger()
        known = {c.get("id") for c in ledger}
        needed = sorted({c["supersedes"] for c in ledger
                         if c.get("run") == args.run and isinstance(c.get("supersedes"), str)})
        need_msg = f"; this run supersedes or disputes {', '.join(needed)}" if needed else ""
        if content == [NONE_LINE[lang]]:
            if needed:
                add(4, start + 1, f"'{NONE_LINE[lang]}' is invalid{need_msg}; list each id")
        elif not content:
            add(4, start, f"'{required[2]}' is empty; write ledger ids or the single line "
                          f"'{NONE_LINE[lang]}'{need_msg}")
        elif not ids:
            add(4, start + 1, f"'{required[2]}' has no ledger ids (c-xxxxxxxx); or use only "
                              f"'{NONE_LINE[lang]}'{need_msg}")
        else:
            for cid in sorted(ids - known):
                add(4, start + 1, f"ledger id {cid} is not in the ledger")
            missing = [c for c in needed if c not in ids]
            if missing:
                add(4, start + 1, f"missing superseded or disputed ids: {', '.join(missing)}")

    # Rule 5
    profile = home() / "profile.md"
    if profile.is_file():
        secrets = []
        for l in profile.read_text(encoding="utf-8", errors="replace").splitlines():
            m = PRIVATE_RE.match(l)
            if m and m.group(1).strip():
                secrets.append(m.group(1).strip().lower())
        for i, l in enumerate(lines):
            if any(s in l.lower() for s in secrets):
                add(5, i + 1, "line contains text marked private in profile.md")
    return problems


def cmd_check(args):
    problems = run_check(args)
    emit({"ok": not problems, "problems": problems})
    if problems:
        print(f"error: report check failed with {len(problems)} problem(s)", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- run-close

def cmd_run_close(args):
    run, run_dir = load_run(args.run)
    problems = run_check(args)
    if problems:
        emit({"ok": False, "problems": problems})
        print("error: run-close requires a passing check", file=sys.stderr)
        return 1
    dest = home() / "reports" / f"{run['run_id']}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(run_dir / "report.md", dest)
    state = load_state()
    if run["run_id"] not in state["runs"]:
        state["runs"].append(run["run_id"])
    if run["mode"] == "scan" and not run.get("days_override"):
        if run.get("partial"):
            per_topic = state.setdefault("topic_last_scan", {})
            for tid in run.get("topics", []):
                per_topic[tid] = run["until"]
        else:
            state["last_scan"] = run["until"]
    write_json(home() / "state.json", state)
    emit({"run_id": run["run_id"], "report": str(run_dir / "report.md"),
          "copied_to": str(dest), "last_scan": state["last_scan"],
          "topic_last_scan": state.get("topic_last_scan", {})})
    return 0


# ---------------------------------------------------------------- cli

def build_parser():
    p = argparse.ArgumentParser(prog="gozcu", description="gozcu plugin tool")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the data home from defaults").set_defaults(func=cmd_init)

    c = sub.add_parser("config", help="read or change settings")
    c.add_argument("action", choices=["get", "set"])
    c.add_argument("key", nargs="?")
    c.add_argument("value", nargs="?")
    c.set_defaults(func=cmd_config)

    r = sub.add_parser("run-open", help="create a run folder")
    r.add_argument("--mode", choices=["scan", "deep"], required=True)
    r.add_argument("--days", type=int)
    r.add_argument("--topic", action="append")
    qg = r.add_mutually_exclusive_group()
    qg.add_argument("--question")
    qg.add_argument("--question-file")
    r.set_defaults(func=cmd_run_open)

    f = sub.add_parser("feeds", help="collect feed items inside the run window")
    f.add_argument("--run", required=True)
    f.set_defaults(func=cmd_feeds)

    l = sub.add_parser("ledger", help="claim ledger operations")
    ls = l.add_subparsers(dest="action", required=True)
    lc = ls.add_parser("context", help="print active claims of a topic")
    lc.add_argument("--topic", required=True)
    lc.add_argument("--limit", type=int, default=CONTEXT_LIMIT)
    ls_show = ls.add_parser("show", help="print the claims a run added and what they supersede")
    ls_show.add_argument("--run", required=True)
    lm = ls.add_parser("merge", help="merge a run's claims/*.jsonl")
    lm.add_argument("--run", required=True)
    li = ls.add_parser("import", help="merge an arbitrary jsonl file")
    li.add_argument("--file", required=True)
    li.add_argument("--run", required=True)
    l.set_defaults(func=cmd_ledger)

    k = sub.add_parser("check", help="validate report.md")
    k.add_argument("--run", required=True)
    k.set_defaults(func=cmd_check)

    cl = sub.add_parser("run-close", help="finish a run after a passing check")
    cl.add_argument("--run", required=True)
    cl.set_defaults(func=cmd_run_close)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except GozcuError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
