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
import html
import json
import os
import re
import shutil
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

USER_AGENT = "gozcu/0.3 (+https://github.com/gokhandiker/gozcu)"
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


def load_sources():
    p = home() / "sources.json"
    if not p.exists():
        return []
    data = read_json(p, "sources.json")
    return data if isinstance(data, list) else []


def hand_sources(sources, topic):
    """Sources of a topic that have no feed and must be checked by hand."""
    return [s for s in sources if isinstance(s, dict) and topic in (s.get("topics") or [])
            and not s.get("feed_url") and isinstance(s.get("id"), str)]


def format_hand_sources(topic, items):
    head = (f"# {topic} — sources to check by hand\n\n"
            "Open each one and note its newest post date under `## Checked` as "
            "`- source: <id> — newest: YYYY-MM-DD` (or `— could not open: <reason>`).\n\n")
    if not items:
        return head + "- (none: every source of this topic has a feed, which `feeds` already read)\n"
    return head + "".join(f"- {s['id']} — {s.get('name') or s['id']} — {s.get('url') or 'n/a'}\n"
                          for s in items)


# ---------------------------------------------------------------- notes-check

MIN_SEARCHES = 3


def required_searches(topic):
    companies = topic.get("companies") or []
    return max(MIN_SEARCHES, -(-len(companies) // 3))


def notes_checked_section(text):
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip().lower() == "## checked"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start + 1:end]


def run_notes_check(args):
    run, run_dir = load_run(args.run)
    topics = {t["id"]: t for t in read_json(home() / "topics.json", "topics.json")
              if isinstance(t, dict) and "id" in t}
    sources = load_sources()
    problems = []
    files = sorted((run_dir / "notes").glob("*.md"))
    if not files:
        problems.append({"file": str(run_dir / "notes"), "message": "no notes files"})
    for f in files:
        section = notes_checked_section(f.read_text(encoding="utf-8", errors="replace"))
        if section is None:
            problems.append({"file": str(f), "message": "missing '## Checked' section"})
            continue
        checked = set()
        searches = 0
        for l in section:
            m = re.match(r"^\s*[-*]\s+source:\s*([^\s—,;]+)", l, re.IGNORECASE)
            if m:
                checked.add(m.group(1).strip().lower())
            if re.match(r"^\s*[-*]\s+search:\s*\S", l, re.IGNORECASE):
                searches += 1
        topic = topics.get(f.stem) if run["mode"] == "scan" else None
        need = required_searches(topic) if topic else MIN_SEARCHES
        if searches < need:
            problems.append({"file": str(f), "message":
                             f"{searches} search line(s) under '## Checked'; at least {need} needed "
                             f"(one '- search: <query> — ...' line per search, companies of the brief covered)"})
        if topic:
            missing = [s["id"] for s in hand_sources(sources, topic["id"]) if s["id"].lower() not in checked]
            if missing:
                problems.append({"file": str(f), "message":
                                 "hand-check sources not listed under '## Checked': " + ", ".join(missing)})
    return problems


def cmd_notes_check(args):
    problems = run_notes_check(args)
    emit({"ok": not problems, "problems": problems})
    if problems:
        print(f"error: notes check failed with {len(problems)} problem(s)", file=sys.stderr)
        return 1
    return 0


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
    sources = load_sources()
    for tid in selected:
        write_text(run_dir / "context" / f"{tid}.md", format_claims(active_claims(tid)[:CONTEXT_LIMIT]))
        write_text(run_dir / "context" / f"{tid}.sources.md", format_hand_sources(tid, hand_sources(sources, tid)))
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


# ---------------------------------------------------------------- publish

PAGE_CSS = Path(__file__).resolve().parent / "page.css"
PAGE_LIMITS = {"stories": 8, "stats": 4, "watch": 10, "quiet": 8, "implications": 6,
               "paragraphs": 8, "bullets": 8, "sources": 40, "corrections": 20}
PAGE_TEXT = {
    "en": {
        "tagline": "How tech companies use AI across the product lifecycle",
        "edition": {"scan": "Scan edition", "deep": "Deep dive"},
        "window": "Window", "brief": "In brief", "via": "Via",
        "implications": "What it means for you", "corrections": "Corrections & updates",
        "watch": {"scan": "Watch list", "deep": "Open questions"},
        "quiet": "Quiet desks", "sources": "Sources", "old": "Old", "new": "New",
        "status": {"superseded": "superseded", "disputed": "disputed"},
        "nothing": "Nothing new in this window.",
        "footer": "{n} new claims · {s} superseded · {d} disputed",
        "source_report": "Source report",
        "archive": "Past editions", "this_edition": "this edition",
        "archive_empty": "No earlier editions yet.",
        "months": ["January", "February", "March", "April", "May", "June", "July",
                   "August", "September", "October", "November", "December"],
        "days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "date": "{day} {month} {year}", "dated": "{weekday}, {day} {month} {year}",
    },
    "tr": {
        "tagline": "Teknoloji şirketleri ürün geliştirmenin her aşamasında yapay zekâyı nasıl kullanıyor",
        "edition": {"scan": "Tarama sayısı", "deep": "Derin inceleme"},
        "window": "Pencere", "brief": "Kısaca", "via": "Kaynak:",
        "implications": "Senin için ne anlama geliyor", "corrections": "Düzeltmeler ve güncellemeler",
        "watch": {"scan": "İzleme listesi", "deep": "Açık sorular"},
        "quiet": "Sakin masalar", "sources": "Kaynaklar", "old": "Eski", "new": "Yeni",
        "status": {"superseded": "superseded", "disputed": "disputed"},
        "nothing": "Bu pencerede yeni bir şey yok.",
        "footer": "{n} yeni iddia · {s} superseded · {d} disputed",
        "source_report": "Kaynak rapor",
        "archive": "Önceki sayılar", "this_edition": "bu sayı",
        "archive_empty": "Henüz önceki sayı yok.",
        "months": ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz",
                   "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"],
        "days": ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"],
        "date": "{day} {month} {year}", "dated": "{day} {month} {year}, {weekday}",
    },
}
LABEL_BADGE = {"company": "co", "vendor": "co", "independent": "ind", "unverified": "unv"}
PAGE_NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")


def page_label_text(lang, label):
    return TAGS[lang][LABELS.index(label)].strip("[]")


def fmt_date(lang, iso, weekday=False):
    d = dt.date.fromisoformat(iso)
    t = PAGE_TEXT[lang]
    pattern = t["dated"] if weekday else t["date"]
    return pattern.format(day=d.day, month=t["months"][d.month - 1], year=d.year,
                          weekday=t["days"][d.weekday()])


def num_key(tok):
    return re.sub(r"[.,]", "", tok).lstrip("0") or "0"


def report_numbers(text):
    """Normalized numbers in the report; separators are dropped so 156.3k matches 156,3 bin."""
    t = re.sub(r"https?://[^\s)>\]]+", " ", text)
    keys = set()
    for tok in re.findall(r"\d+(?:[.,]\d+)*", t):
        keys.add(num_key(tok))
        keys.add(num_key(re.split(r"[.,]", tok)[0]))      # rounded form: 156.3 -> 156
    return keys


def page_figures(text):
    """Numbers in a page string that count as figures (same idea as has_figure)."""
    if not has_figure(text):
        return []
    t = strip_noise(text)
    out = []
    for m in PAGE_NUM.finditer(t):
        tok = m.group()
        if re.fullmatch(r"(?:199\d|20\d\d)", tok):
            continue
        before, after = t[max(0, m.start() - 2):m.start()], t[m.end():m.end() + 2]
        if len(re.sub(r"\D", "", tok)) >= 2 or "%" in before or re.match(r"\s?[%×x]", after):
            out.append(tok)
    return out


def page_paths(run, run_dir, lang):
    page_json = run_dir / f"page.{lang}.json"
    html_name = f"{run['run_id']}.html" if lang == run.get("language", "en") else f"{run['run_id']}.{lang}.html"
    return {"page_json": page_json, "page_html": run_dir / f"page.{lang}.html",
            "published": home() / "reports" / html_name}


def validate_page(page, run, run_dir, lang):
    problems = []

    def add(path, msg):
        problems.append({"path": path, "message": msg})

    if not isinstance(page, dict):
        add("$", "page must be a JSON object")
        return problems
    report_text = (run_dir / "report.md").read_text(encoding="utf-8", errors="replace")
    report_urls = {norm_url(u) for u in re.findall(r"https?://[^\s)>\]]+", report_text)}
    numbers = report_numbers(report_text)
    secrets = []
    profile = home() / "profile.md"
    if profile.is_file():
        for l in profile.read_text(encoding="utf-8", errors="replace").splitlines():
            m = PRIVATE_RE.match(l)
            if m and m.group(1).strip():
                secrets.append(m.group(1).strip().lower())

    def text(obj, key, path, required=True, maxlen=600, figures_need_label=None):
        v = obj.get(key) if isinstance(obj, dict) else None
        if v is None or (isinstance(v, str) and not v.strip()):
            if required:
                add(f"{path}.{key}", "missing or empty")
            return ""
        if not isinstance(v, str):
            add(f"{path}.{key}", "must be a string")
            return ""
        if len(v) > maxlen:
            add(f"{path}.{key}", f"longer than {maxlen} characters")
        if "<" in v and re.search(r"<[a-zA-Z/!]", v):
            add(f"{path}.{key}", "must be plain text, no HTML")
        for tok in page_figures(v):
            if num_key(tok) not in numbers:
                add(f"{path}.{key}", f"figure '{tok}' does not appear in report.md")
        if figures_need_label is False and page_figures(v):
            add(f"{path}.{key}", "contains a figure but the item has no label")
        if any(s in v.lower() for s in secrets):
            add(f"{path}.{key}", "contains text marked private in profile.md")
        return v

    def label(obj, path, required=True):
        v = obj.get("label") if isinstance(obj, dict) else None
        if v is None and not required:
            return None
        if v not in LABELS:
            add(f"{path}.label", f"must be one of {', '.join(LABELS)}")
            return None
        return v

    def url_obj(obj, key, path, required=True):
        v = obj.get(key) if isinstance(obj, dict) else None
        if v is None:
            if required:
                add(f"{path}.{key}", "missing")
            return
        if not isinstance(v, dict):
            add(f"{path}.{key}", "must be an object with title and url")
            return
        text(v, "title", f"{path}.{key}", maxlen=200)
        u = v.get("url")
        if not isinstance(u, str) or not re.match(r"https?://\S+$", u.strip()):
            add(f"{path}.{key}.url", "must be an http(s) URL")
        elif norm_url(u) not in report_urls:
            add(f"{path}.{key}.url", f"URL does not appear in report.md: {u}")
        d = v.get("date")
        if d is not None and not valid_date(d):
            add(f"{path}.{key}.date", "must be YYYY-MM-DD or null")

    def items(key, path=None, required=False):
        v = page.get(key)
        path = path or key
        if v is None:
            if required:
                add(path, "missing")
            return []
        if not isinstance(v, list):
            add(path, "must be a list")
            return []
        if len(v) > PAGE_LIMITS.get(key, 20):
            add(path, f"more than {PAGE_LIMITS.get(key, 20)} entries")
        return v

    def str_list(obj, key, path):
        v = obj.get(key, [])
        if not isinstance(v, list):
            add(f"{path}.{key}", "must be a list of strings")
            return
        if len(v) > PAGE_LIMITS.get(key, 8):
            add(f"{path}.{key}", f"more than {PAGE_LIMITS.get(key, 8)} entries")
        for i, s in enumerate(v):
            text({"x": s}, "x", f"{path}.{key}[{i}]", maxlen=900)

    def story(obj, path):
        if not isinstance(obj, dict):
            add(path, "must be an object")
            return
        text(obj, "kicker", path, maxlen=80)
        text(obj, "headline", path, maxlen=160)
        text(obj, "dek", path, required=False, maxlen=300)
        text(obj, "note", path, required=False, maxlen=200)
        if not obj.get("paragraphs"):
            add(f"{path}.paragraphs", "needs at least one paragraph")
        str_list(obj, "paragraphs", path)
        str_list(obj, "bullets", path)
        stats = obj.get("stats", [])
        if not isinstance(stats, list) or len(stats) > PAGE_LIMITS["stats"]:
            add(f"{path}.stats", f"must be a list of at most {PAGE_LIMITS['stats']} entries")
            stats = []
        for i, s in enumerate(stats):
            text(s, "value", f"{path}.stats[{i}]", maxlen=24)
            text(s, "caption", f"{path}.stats[{i}]", maxlen=80)
        url_obj(obj, "source", path)
        label(obj, path)

    if page.get("language") != lang:
        add("language", f"must be '{lang}'")
    text(page, "brief", "$", maxlen=900)
    lead = page.get("lead")
    stories = items("stories")
    if lead is None:
        if stories:
            add("lead", "missing while stories are present; the first story should be the lead")
    else:
        story(lead, "lead")
    for i, s in enumerate(stories):
        story(s, f"stories[{i}]")

    imp = page.get("implications")
    if imp is not None:
        if not isinstance(imp, dict):
            add("implications", "must be an object with note and items")
        else:
            text(imp, "note", "implications", required=False, maxlen=300)
            lst = imp.get("items", [])
            if not isinstance(lst, list) or len(lst) > PAGE_LIMITS["implications"]:
                add("implications.items", f"must be a list of at most {PAGE_LIMITS['implications']} entries")
                lst = []
            for i, it in enumerate(lst):
                lab = label(it, f"implications.items[{i}]", required=False)
                text(it, "text", f"implications.items[{i}]", maxlen=900,
                     figures_need_label=None if lab else False)

    needed = []
    if run["mode"] == "scan":
        needed = sorted({c["supersedes"] for c in read_ledger()
                         if c.get("run") == run["run_id"] and isinstance(c.get("supersedes"), str)})
    corr = items("corrections")
    seen = set()
    for i, c in enumerate(corr):
        path = f"corrections[{i}]"
        if not isinstance(c, dict):
            add(path, "must be an object")
            continue
        oid = c.get("old_id")
        if not isinstance(oid, str) or not re.fullmatch(r"c-[0-9a-f]{8}", oid):
            add(f"{path}.old_id", "must be a ledger id c-xxxxxxxx")
        else:
            seen.add(oid)
        nid = c.get("new_id")
        if nid is not None and (not isinstance(nid, str) or not re.fullmatch(r"c-[0-9a-f]{8}", nid)):
            add(f"{path}.new_id", "must be a ledger id c-xxxxxxxx or null")
        if c.get("kind") not in ("superseded", "disputed"):
            add(f"{path}.kind", "must be superseded or disputed")
        text(c, "old", path, maxlen=600)
        text(c, "new", path, maxlen=600)
        url_obj(c, "old_source", path, required=False)
        url_obj(c, "new_source", path)
        label(c, path)
    missing = [cid for cid in needed if cid not in seen]
    if missing:
        add("corrections", f"missing superseded or disputed ids: {', '.join(missing)}")

    for key in ("watch", "quiet"):
        for i, it in enumerate(items(key)):
            text(it, "title", f"{key}[{i}]", maxlen=120)
            body = text(it, "text", f"{key}[{i}]", maxlen=600)
            if key == "quiet" and page_figures(body):
                add(f"quiet[{i}].text", "quiet desks must not contain figures")
    for i, s in enumerate(items("sources", required=True)):
        url_obj({"s": s}, "s", f"sources[{i}]")
        label(s, f"sources[{i}]")
    return problems


def _esc(s):
    return html.escape(s or "", quote=True)


def _badge(lang, label):
    if not label:
        return ""
    return f'<span class="badge {LABEL_BADGE[label]}">{_esc(page_label_text(lang, label))}</span>'


def _link(src):
    return f'<a href="{_esc(src["url"].strip())}">{_esc(src["title"])}</a>'


def render_page(page, run, lang, counts, archive=None):
    t = PAGE_TEXT[lang]
    mode = run["mode"]
    out = []
    w = out.append
    title = f"gözcü — {fmt_date(lang, run['until'])}"
    w("<!DOCTYPE html>")
    w(f'<html lang="{lang}">\n<head>\n<meta charset="utf-8">')
    w('<meta name="viewport" content="width=device-width, initial-scale=1">')
    w(f"<title>{_esc(title)}</title>")
    w("<style>\n" + PAGE_CSS.read_text(encoding="utf-8") + "</style>\n</head>\n<body>\n<div class=\"shell\">")
    w(render_archive(archive or [], run["run_id"], lang))
    w('<div class="page">')
    window = f"{fmt_date(lang, run['since'])} – {fmt_date(lang, run['until'])}"
    w('<div class="topline">'
      f"<span>{_esc(fmt_date(lang, run['until'], weekday=True))}</span>"
      f"<span>{_esc(t['window'])}: {_esc(window)}</span>"
      f"<span>{_esc(t['edition'][mode])}</span></div>")
    w(f'<header class="masthead"><h1>gözcü</h1><p class="tag">{_esc(t["tagline"])}</p>')
    if mode == "deep" and run.get("question"):
        w(f'<p class="question">{_esc(run["question"])}</p>')
    w("</header>")

    lead = page.get("lead")
    stories = page.get("stories") or []
    nav = []
    if lead:
        nav.append(("lead", lead["kicker"].split("·")[0].strip(), ""))
    for i, s in enumerate(stories):
        nav.append((f"story-{i}", s["kicker"].split("·")[0].strip(), ""))
    if page.get("quiet"):
        nav.append(("quiet", t["quiet"], "quiet"))
    if page.get("corrections"):
        nav.append(("corrections", t["corrections"], ""))
    if page.get("watch"):
        nav.append(("watch", t["watch"][mode], ""))
    seen_nav, links = set(), []
    for anchor, label_text, cls in nav:
        if label_text in seen_nav:
            continue
        seen_nav.add(label_text)
        c = f' class="{cls}"' if cls else ""
        links.append(f'<a href="#{anchor}"{c}>{_esc(label_text)}</a>')
    w('<nav class="sections">' + "".join(links) + "</nav>")
    w(f'<div class="brief"><strong>{_esc(t["brief"])}</strong> {_esc(page["brief"])}</div>')

    def source_line(s):
        date = f" · {_esc(fmt_date(lang, s['source']['date']))}" if s["source"].get("date") else ""
        return f'<p class="src">{_link(s["source"])}{date} {_badge(lang, s["label"])}</p>'

    def side_story(s, anchor):
        parts = [f'<div class="story" id="{anchor}"><div class="kicker">{_esc(s["kicker"])}</div>',
                 f'<h3>{_esc(s["headline"])}</h3>']
        if s.get("dek"):
            parts.append(f"<p><em>{_esc(s['dek'])}</em></p>")
        paras = s.get("paragraphs") or []
        parts.append("".join(f"<p>{_esc(p)}</p>" for p in paras[:1]))
        if s.get("bullets"):
            parts.append("<ul>" + "".join(f"<li>{_esc(b)}</li>" for b in s["bullets"]) + "</ul>")
        parts.append("".join(f"<p>{_esc(p)}</p>" for p in paras[1:]))
        if s.get("stats"):
            parts.append('<div class="stats">' + "".join(
                f'<div class="stat"><div class="n">{_esc(x["value"])}</div><div class="l">{_esc(x["caption"])}</div></div>'
                for x in s["stats"]) + "</div>")
        parts.append(source_line(s) + "</div>")
        return "".join(parts)

    if lead:
        w('<div class="front"><article class="lead" id="lead">')
        w(f'<div class="kicker">{_esc(lead["kicker"])}</div><h2>{_esc(lead["headline"])}</h2>')
        if lead.get("dek"):
            w(f'<p class="dek">{_esc(lead["dek"])}</p>')
        date = f", {_esc(fmt_date(lang, lead['source']['date']))}" if lead["source"].get("date") else ""
        note = f"<span>{_esc(lead['note'])}</span>" if lead.get("note") else ""
        w(f'<div class="byline"><span>{_esc(t["via"])} {_link(lead["source"])}{date}</span>'
          f"{_badge(lang, lead['label'])}{note}</div>")
        w('<div class="body">' + "".join(f"<p>{_esc(p)}</p>" for p in lead["paragraphs"]) + "</div>")
        if lead.get("bullets"):
            w("<ul>" + "".join(f"<li>{_esc(b)}</li>" for b in lead["bullets"]) + "</ul>")
        if lead.get("stats"):
            w('<div class="stats">' + "".join(
                f'<div class="stat"><div class="n">{_esc(x["value"])}</div><div class="l">{_esc(x["caption"])}</div></div>'
                for x in lead["stats"]) + "</div>")
        w("</article>")
        w('<aside class="side">' + "".join(side_story(s, f"story-{i}") for i, s in enumerate(stories)) + "</aside>")
        w("</div>")
    else:
        w(f'<p class="nothing">{_esc(t["nothing"])}</p>')

    imp = page.get("implications") or {}
    corr = page.get("corrections") or []
    watch = page.get("watch") or []
    if imp.get("items") or corr or watch:
        w('<div class="lower"><section>')
        if imp.get("items"):
            w(f"<h2>{_esc(t['implications'])}</h2>")
            if imp.get("note"):
                w(f'<p class="note">{_esc(imp["note"])}</p>')
            w("<ol>" + "".join(f"<li>{_esc(it['text'])} {_badge(lang, it.get('label'))}</li>"
                               for it in imp["items"]) + "</ol>")
        w("</section><section>")
        if corr:
            w(f'<h2 id="corrections">{_esc(t["corrections"])}</h2>')
            for c in corr:
                ids = c["old_id"] + (f" → {c['new_id']}" if c.get("new_id") else "")
                srcs = (_link(c["old_source"]) + " → " if c.get("old_source") else "") + _link(c["new_source"])
                w('<div class="correction">'
                  f'<span class="id">{_esc(ids)} · {_esc(t["status"][c["kind"]])}</span>'
                  f'<div class="row"><b>{_esc(t["old"])}</b><span class="old">{_esc(c["old"])}</span>'
                  f'<b>{_esc(t["new"])}</b><span>{_esc(c["new"])}</span></div>'
                  f'<p class="src" style="margin-top:10px">{srcs} {_badge(lang, c["label"])}</p></div>')
        if watch:
            style = ' style="margin-top:22px"' if corr else ""
            w(f'<h2 id="watch"{style}>{_esc(t["watch"][mode])}</h2><ul>')
            w("".join(f"<li><b>{_esc(it['title'])}:</b> {_esc(it['text'])}</li>" for it in watch) + "</ul>")
        w("</section></div>")

    quiet = page.get("quiet") or []
    if quiet:
        w(f'<section class="full" id="quiet"><h2>{_esc(t["quiet"])}</h2><div class="quietdesk">')
        w("".join(f"<div><b>{_esc(q['title'])}</b>{_esc(q['text'])}</div>" for q in quiet) + "</div></section>")

    w(f'<section class="full"><h2>{_esc(t["sources"])}</h2><ol class="sources">')
    for s in page.get("sources") or []:
        date = f" — {_esc(fmt_date(lang, s['date']))}" if s.get("date") else ""
        w(f"<li>{_link(s)} — {_badge(lang, s['label'])}{date}</li>")
    w("</ol></section>")
    footer = t["footer"].format(n=counts["added"], s=counts["superseded"], d=counts["disputed"])
    w(f"<footer><span>gözcü {_esc(run['run_id'])} · {_esc(footer)}</span>"
      f"<span>{_esc(t['source_report'])}: {_esc(run['run_id'])}.md</span></footer>")
    w("</div>\n</div>")
    w(ARCHIVE_SCRIPT.replace("__LANG__", lang).replace("__RUN__", run["run_id"]))
    w("</body>\n</html>\n")
    return "\n".join(out)


def archive_entries():
    """Published pages per language, newest run first.

    For each finished run, the page in the wanted language is listed; when
    the run has none, its page in the other language is listed instead.
    """
    state = load_state()
    result = {lang: [] for lang in TAGS}
    for run_id in reversed(state.get("runs") or []):
        try:
            run, run_dir = load_run(run_id)
        except GozcuError:
            continue
        pages = {}
        for lang in TAGS:
            dest = page_paths(run, run_dir, lang)["published"]
            if dest.is_file():
                headline = None
                pj = run_dir / f"page.{lang}.json"
                if pj.is_file():
                    try:
                        lead = json.loads(pj.read_text(encoding="utf-8")).get("lead") or {}
                        headline = lead.get("headline") if isinstance(lead.get("headline"), str) else None
                    except (ValueError, RecursionError, AttributeError):
                        headline = None
                pages[lang] = {"run_id": run["run_id"], "date": run["until"], "mode": run["mode"],
                               "headline": headline, "href": dest.name, "lang": lang}
        for lang in TAGS:
            entry = pages.get(lang) or next(iter(pages.values()), None)
            if entry:
                result[lang].append(entry)
    return result


def render_archive(entries, current_run, lang):
    t = PAGE_TEXT[lang]
    items = []
    for e in entries:
        cur = e["run_id"] == current_run
        kind = t["edition"][e["mode"]]
        tag = f' <span class="lang">{_esc(e["lang"].upper())}</span>' if e["lang"] != lang else ""
        head = f'<span class="h">{_esc(e["headline"])}</span>' if e.get("headline") else ""
        mark = f'<span class="cur">{_esc(t["this_edition"])}</span>' if cur else ""
        cls = ' class="current"' if cur else ""
        items.append(f'<li{cls}><a href="{_esc(e["href"])}"><span class="d">{_esc(fmt_date(lang, e["date"]))}</span>'
                     f'<span class="k">{_esc(kind)}{tag}</span>{head}{mark}</a></li>')
    empty = "" if any(e["run_id"] != current_run for e in entries) else f'<p class="empty">{_esc(t["archive_empty"])}</p>'
    return (f'<aside class="archive"><h2>{_esc(t["archive"])}</h2>'
            f'<ul id="archive-list">{"".join(items)}</ul>{empty}</aside>')


ARCHIVE_SCRIPT = """<script src="archive.js"></script>
<script>
(function () {
  var data = window.GOZCU_ARCHIVE, lang = "__LANG__", current = "__RUN__";
  if (!data || !data.entries || !data.entries[lang]) return;
  var t = data.text[lang], list = document.getElementById("archive-list");
  if (!list) return;
  while (list.firstChild) list.removeChild(list.firstChild);
  data.entries[lang].forEach(function (e) {
    var li = document.createElement("li"), a = document.createElement("a");
    if (e.run_id === current) li.className = "current";
    a.href = e.href;
    function span(cls, text) { var s = document.createElement("span"); s.className = cls; s.textContent = text; return s; }
    a.appendChild(span("d", e.date_text));
    var k = span("k", t.edition[e.mode]);
    if (e.lang !== lang) k.appendChild(span("lang", e.lang.toUpperCase()));
    a.appendChild(k);
    if (e.headline) a.appendChild(span("h", e.headline));
    if (e.run_id === current) a.appendChild(span("cur", t.this_edition));
    li.appendChild(a);
    list.appendChild(li);
  });
  var empty = document.querySelector(".archive .empty");
  if (empty && data.entries[lang].some(function (e) { return e.run_id !== current; })) empty.remove();
})();
</script>"""


def write_archive_js(entries):
    data = {"entries": {lang: [dict(e, date_text=fmt_date(lang, e["date"])) for e in lst]
                        for lang, lst in entries.items()},
            "text": {lang: {"edition": PAGE_TEXT[lang]["edition"], "this_edition": PAGE_TEXT[lang]["this_edition"]}
                     for lang in TAGS}}
    body = json.dumps(data, ensure_ascii=True).replace("</", "<\\/")
    write_text(home() / "reports" / "archive.js", f"window.GOZCU_ARCHIVE = {body};\n")


def run_counts(run_id):
    ledger = read_ledger()
    by_id = {c.get("id"): c for c in ledger}
    mine = [c for c in ledger if c.get("run") == run_id]
    counts = {"added": len(mine), "superseded": 0, "disputed": 0}
    for c in mine:
        old = by_id.get(c.get("supersedes"))
        if old and old.get("status") in ("superseded", "disputed"):
            counts[old["status"]] += 1
    return counts


def cmd_publish(args):
    require_home()
    run_id = args.run
    if run_id is None:
        runs = load_state().get("runs") or []
        if not runs:
            raise GozcuError("no finished run to publish; run /gozcu:scan first")
        run_id = runs[-1]
    run, run_dir = load_run(run_id)
    lang = args.lang or load_config().get("language", "en")
    if lang not in TAGS:
        raise GozcuError(f"language must be one of {', '.join(TAGS)}")
    paths = page_paths(run, run_dir, lang)
    if args.plan:
        emit({"run_id": run["run_id"], "mode": run["mode"], "language": lang,
              "run_language": run.get("language", "en"),
              "report": str(run_dir / "report.md"),
              "notes": [str(p) for p in sorted((run_dir / "notes").glob("*.md"))],
              **{k: str(v) for k, v in paths.items()}})
        return 0
    problems = run_check(argparse.Namespace(run=run["run_id"]))
    if problems:
        emit({"ok": False, "problems": problems})
        print("error: publish requires a report that passes check", file=sys.stderr)
        return 1
    if not paths["page_json"].is_file():
        raise GozcuError(f"page file not found at {paths['page_json']}; the editor writes it first")
    try:
        page = json.loads(paths["page_json"].read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as e:
        emit({"ok": False, "problems": [{"path": "$", "message": f"invalid JSON: {e}"}]})
        return 1
    problems = validate_page(page, run, run_dir, lang)
    if problems:
        emit({"ok": False, "problems": problems})
        print(f"error: page check failed with {len(problems)} problem(s)", file=sys.stderr)
        return 1
    counts = run_counts(run["run_id"])
    write_text(paths["published"], render_page(page, run, lang, counts))
    archive = archive_entries()
    html_text = render_page(page, run, lang, counts, archive[lang])
    write_text(paths["page_html"], html_text)
    write_text(paths["published"], html_text)
    write_archive_js(archive)
    opened = False
    if args.open:
        import webbrowser
        opened = webbrowser.open(paths["published"].resolve().as_uri())
    emit({"ok": True, "run_id": run["run_id"], "language": lang,
          "page_html": str(paths["page_html"]), "published": str(paths["published"]),
          "opened": opened})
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

    nc = sub.add_parser("notes-check", help="check that researchers covered their checklist")
    nc.add_argument("--run", required=True)
    nc.set_defaults(func=cmd_notes_check)

    k = sub.add_parser("check", help="validate report.md")
    k.add_argument("--run", required=True)
    k.set_defaults(func=cmd_check)

    cl = sub.add_parser("run-close", help="finish a run after a passing check")
    cl.add_argument("--run", required=True)
    cl.set_defaults(func=cmd_run_close)

    pb = sub.add_parser("publish", help="render the news page of a finished run")
    pb.add_argument("--run", help="run id (default: the last finished run)")
    pb.add_argument("--lang", choices=sorted(TAGS), help="page language (default: config language)")
    pb.add_argument("--plan", action="store_true", help="print the input and output paths only")
    pb.add_argument("--open", action="store_true", help="open the published page in the browser")
    pb.set_defaults(func=cmd_publish)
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
