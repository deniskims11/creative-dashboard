#!/usr/bin/env python3
"""Build the dashboard manifest from a Meta Ads Manager ad-level CSV export.

The team renamed the account's ads to a pipe-delimited taxonomy:

    Ad No | Product | Angle | Sub-Angle | Concept | ICP | Script | Format | Awareness
          [| Strategist [| Editor [| Hook]]]

so the dimensions are read straight off the ad name. Ads that still carry a
legacy name fall back to the reviewed MASTER workbook (matched on Meta ad id,
then on the old name), and otherwise show as "(untagged)".

The same creative usually runs as several Meta ads (duplicated into other ad
sets, "- Copy" suffixes), so rows are rolled up to one record per creative.

Meta export columns used: Ad name, Ad ID, Campaign name, Ad set name,
Amount spent (USD), Purchases, Purchases conversion value, Impressions,
Link clicks, Reporting starts / ends, Attribution setting.

Optionally joins a Triple Whale per-ad export (SQL editor, pixel_joined_tvf,
channel facebook-ads, Triple Attribution, 7_days) on Meta ad id:
    ad_id,spend,pixel_rev,pixel_orders,nc_rev,nc_orders,new_visitors,visitors,sessions,first_day
When present, Triple Whale pixel revenue/orders are the primary lens, NC
metrics and new-visitor share are filled in, and the launch date is the ad's
first spend day. Without it, revenue is Meta-attributed and has_nc = False.
"""
import csv
import gzip
import json
import pathlib
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from parse_ad_name import parse_ad_name, parse_campaign

ACCOUNT = "act_944402037249956"
NR_BUSINESS = "1824899207956323"  # Natural Rems business portfolio


def ads_manager_url(account, ad_id):
    """Ads Manager link that opens the ad inside its own ad account."""
    from urllib.parse import quote
    act = str(account or "").removeprefix("act_")
    if not act:
        return f"https://adsmanager.facebook.com/adsmanager/manage/ads?selected_ad_ids={ad_id}"
    # All six NR accounts sit in the Natural Rems business portfolio; passing it
    # keeps Ads Manager from opening the viewer's personal business instead.
    # The ad's edit view shows its preview and also opens archived/deleted ads.
    return (f"https://adsmanager.facebook.com/adsmanager/manage/ads/edit/standalone?act={act}"
            f"&business_id={NR_BUSINESS}&global_scope_id={NR_BUSINESS}&selected_ad_ids={ad_id}")
THUMB_CDN = "https://files.triplewhale.com/thumbnails/facebook-ads"
VIDEOS = {}  # Meta ad ID -> video URL (raw/tw_video.json, from fetch_tw_sql.py)
TAXONOMY = ["creative_no", "product", "angle", "sub_angle", "concept", "icp",
            "script", "format", "awareness_stage"]
EXTRA = ["strategist", "editor", "hook"]
COPY_RE = re.compile(r"\s*[-–]\s*Copy(\s*\d+)?\s*$", re.I)
# "- Copy" also lands mid-name on renamed ads: "J70_V3 - Copy | Seamoss | …"
COPY_MID_RE = re.compile(r"\s*[-–]\s*Copy(\s*\d+)?\s*(?=\|)", re.I)

# Strategist tags. Older names carry the strategist only as a prefix/tag; the
# team confirmed WLD / WNR / WNM are Walid's; YVS, NRJ, T and (NR)BP are Yves's. N<n> (Walid)
# and NRYM (Yves) are taken from the renamed ads that also name the strategist.
STRATEGIST_TAGS = {"WLD": "Walid", "WNR": "Walid", "WNM": "Walid", "YVS": "Yves", "NRYM": "Yves",
                   "NRJ": "Yves", "NRBP": "Yves", "BP": "Yves", "T": "Yves"}
STRATEGIST_PREFIX_RE = re.compile(
    r"^(WLD|WNR|WNM|YVS|NRYM|NRJ|NRBP)(?=[\d_\s|]|$)|^(BP|T)(?=_?\d)|^(N)\d+(?=[_\s|]|$)", re.I)
STRATEGIST_TOKEN_RE = re.compile(r"(?:^|_)(WLD|YVS|WNR|WNM)(?=_|$)", re.I)
STRATEGIST_NAMES = {"walid": "Walid", "yves": "Yves", "wld": "Walid", "yvs": "Yves"}


def strategist_of(name, tagged=None):
    """Strategist from the ad name's own slot, else from the strategist's tag prefix."""
    if tagged:
        t = tagged.strip()
        return STRATEGIST_NAMES.get(t.lower(), t)
    n = (name or "").strip()
    m = STRATEGIST_PREFIX_RE.match(n)
    if m:
        return "Walid" if m.group(3) else STRATEGIST_TAGS[(m.group(1) or m.group(2)).upper()]
    m = STRATEGIST_TOKEN_RE.search(n.split("|")[0])
    return STRATEGIST_TAGS[m.group(1).upper()] if m else None


VERSION_TAIL_RE = re.compile(r"([_\s-]+(V\d+[A-Z]?|H\d+|HOOK[A-Z]))+$", re.I)


def creative_key(name, legacy_key=None):
    """One key per creative: versions (V1/V2…), hooks and copies roll together."""
    n = clean(name)
    if "|" not in n and n.count(SPACED_SEP) >= 8:
        # Agency " _ " names restart their numbers per batch (001, 002…), so the
        # creative is identified by its taxonomy rather than the number.
        return "|".join(p.strip().upper() for p in n.split(SPACED_SEP)[1:9])
    head = n.split("|")[0].strip() if "|" in n else (legacy_key or n)
    return VERSION_TAIL_RE.sub("", head.strip()).strip(" _-").upper() or n.upper()


def num(v):
    try:
        return float(str(v).replace("$", "").replace(",", "")) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def clean(name):
    """Strip any number of trailing '- Copy' / '- Copy 2' suffixes."""
    name = COPY_MID_RE.sub(" ", (name or "").strip())
    while COPY_RE.search(name):
        name = COPY_RE.sub("", name).strip()
    return name


UNDERSCORE_AWARE = {"UA": "Unaware", "PA": "Problem Aware", "SA": "Solution Aware",
                    "PRA": "Product Aware", "MA": "Most Aware"}
UNDERSCORE_PRODUCT = {"SM": "Seamoss"}


def parse_underscore(name):
    """The same taxonomy written with '_' instead of '|':
    95_SM_MUCUS_THROAT CLEARING_BOGO_MFB55+_<script>_BROLL + VO_MA_WLD_ASIM[_hook]_V3"""
    n = clean(name)
    if not re.match(r"^\d+_", n):
        return None
    parts = [p.strip() for p in VERSION_TAIL_RE.sub("", n).split("_")]
    if len(parts) < 10 or parts[8].upper() not in UNDERSCORE_AWARE:
        return None
    t = lambda v: v.title() if v and v.isupper() else v
    out = {"creative_no": parts[0], "product": UNDERSCORE_PRODUCT.get(parts[1].upper(), parts[1]),
           "angle": LEGACY_ANGLE.get(parts[2].upper()) or t(parts[2]), "sub_angle": t(parts[3]),
           "concept": t(parts[4]), "icp": parts[5], "script": t(parts[6]), "format": t(parts[7]),
           "awareness_stage": UNDERSCORE_AWARE[parts[8].upper()]}
    rest = [p for p in parts[9:] if p and p.upper() != "NONE"]
    out["strategist"] = STRATEGIST_TAGS.get(rest[0].upper(), rest[0]) if rest else None
    out["editor"] = rest[1] if len(rest) > 1 else None
    out["hook"] = rest[2] if len(rest) > 2 else None
    return out


SPACED_SEP = " _ "  # "V3 _ Seamoss _ Gut _ Bloating _ …": the pipe taxonomy typed with " _ "


def parse_pipe(name):
    n = clean(name)
    parts = [p.strip() for p in n.split("|")]
    if len(parts) < 9 and n.count(SPACED_SEP) >= 8:
        parts = [p.strip() for p in n.split(SPACED_SEP)]
        if re.fullmatch(r"V\d+", parts[0], re.I):  # leading slot is a version, not an ad number
            parts[0] = ""
    if len(parts) < 9:
        return parse_underscore(name)
    out = {k: (clean(parts[i]) if i == 0 else parts[i]) or None for i, k in enumerate(TAXONOMY)}
    for i, k in enumerate(EXTRA, start=9):
        out[k] = parts[i] if len(parts) > i and parts[i] else None
    return out


def parse_nr(name):
    """NR_10.15.26_[batch_]TY_Video_Sea_Moss_Gummies_Green_Apple_<Concept>_TOF_1[_HookA]"""
    m = re.match(r"NR_(\d{2})\.(\d{2})\.(\d{2})_", name)
    if not m:
        return None
    toks = name.split("_")
    fmt = next((t for t in toks if t in ("Video", "Static")), None)
    stage = next((t for t in toks if t in ("TOF", "MOF", "BOF")), None)
    return {"format": fmt, "funnel": stage,
            "date": f"{m.group(3)}{m.group(1)}{m.group(2)}"}


def load_master(path):
    if not path or not path.exists():
        return {}, {}
    if path.suffix == ".json":
        # Committed tag lookup (data/master_tags.json) so the scheduled refresh
        # doesn't need the workbook. Regenerate with --dump-master.
        m = json.loads(path.read_text())
        return m["by_id"], m["by_name"]
    from xlsx_read import read_sheet
    rows = read_sheet(str(path), "xl/worksheets/sheet1.xml")
    head = [str(h or "").strip() for h in rows[0]]
    ix = {h: i for i, h in enumerate(head)}
    cols = {"creative_no": "Ad Number", "product": "Product", "angle": "Angle",
            "sub_angle": "Sub-Angle", "concept": "Concept", "icp": "ICP",
            "script": "Script", "format": "Format", "awareness_stage": "Awareness Stage"}
    by_id, by_name = {}, {}
    for r in rows[1:]:
        get = lambda c: (str(r[ix[c]]).strip() if c in ix and ix[c] < len(r) and r[ix[c]] not in (None, "") else None)
        rec = {k: get(c) for k, c in cols.items()}
        if not rec["angle"]:
            continue
        if get("Ad ID"):
            by_id[get("Ad ID")] = rec
        if get("Previous Ad Name"):
            by_name[clean(get("Previous Ad Name"))] = rec
    return by_id, by_name


def load_tw(path):
    if not path or not path.exists():
        return {}
    return {r["ad_id"]: r for r in csv.DictReader(open(path, encoding="utf-8-sig"))}


# Legacy parser codes -> the renamed taxonomy's angle names.
LEGACY_ANGLE = {"MUCUS": "Mucus", "JOINT": "Joint", "HEART": "Heart Health",
                "BLOOD PRESSURE": "Heart Health", "BLOOD FLOW": "Heart Health",
                "TESTO": "Testosterone", "SUPERFOOD": "Superfood", "KIDNEY": "Kidney",
                "THYROID": "Thyroid", "GUM": "Gum", "WEIGHT LOSS": "Weight Loss",
                "SEA MOSS": None}
MATURE_DAYS = 14
AWARENESS = ["Unaware", "Problem Aware", "Solution Aware", "Product Aware", "Most Aware"]
FUNNEL_OF = {"Unaware": "TOF", "Problem Aware": "TOF", "Solution Aware": "MOF",
             "Product Aware": "BOF", "Most Aware": "BOF"}


def norm_awareness(v):
    """'Problem Aware-BED-RITUAL_V1', 'Problem Aware.' -> 'Problem Aware'."""
    if not v:
        return None
    low = v.lower()
    return next((a for a in AWARENESS if low.startswith(a.lower())), v)


def load_semi(path, cols):
    """Semicolon files exported from the Triple Whale SQL editor (header row first)."""
    if not path or not path.exists():
        return []
    lines = path.read_text().splitlines()
    return [dict(zip(cols, l.split(";", len(cols) - 1))) for l in lines[1:] if l.strip()]


def build(csv_path, master_path, tw_path=None, launch_path=None, weekly_path=None, daily_path=None):
    rows = list(csv.DictReader(open(csv_path, encoding="utf-8-sig")))
    tw = load_tw(tw_path)
    launch = {r["ad_id"]: r for r in load_semi(
        launch_path, ["ad_id", "first_day", "spend_d14", "rev_d14", "nc_rev_d14", "image_url"])}
    weekly = defaultdict(list)
    for r in load_semi(weekly_path, ["ad_id", "week", "spend", "rev", "nc_rev", "nc_orders"]):
        weekly[r["ad_id"]].append(r)
    weeks = sorted({r["week"] for rs in weekly.values() for r in rs})
    # Daily per-ad Triple Whale rows. When present they are the single source of
    # truth for every metric, so any date range the UI selects sums to the same
    # numbers as the full window.
    daily = defaultdict(list)
    for r in load_semi(daily_path, ["ad_id", "date", "spend", "rev", "orders", "nc_rev",
                                    "nc_orders", "new_visitors", "visitors", "impressions", "clicks"]):
        daily[r["ad_id"]].append(r)
    days = sorted({r["date"] for rs in daily.values() for r in rs})
    didx = {d: i for i, d in enumerate(days)}
    widx = {w: i for i, w in enumerate(weeks)}
    by_id, by_name = load_master(master_path)
    starts = sorted(r["Reporting starts"] for r in rows if r.get("Reporting starts"))
    ends = sorted(r["Reporting ends"] for r in rows if r.get("Reporting ends"))
    attribution = Counter(r.get("Attribution setting") for r in rows).most_common(1)[0][0]

    groups = defaultdict(list)
    for r in rows:
        if num(r.get("Amount spent (USD)")) <= 0:
            continue
        groups[clean(r["Ad name"])].append(r)

    ads = []
    for key, rs in groups.items():
        spend = sum(num(r["Amount spent (USD)"]) for r in rs)
        rev = sum(num(r["Purchases conversion value"]) for r in rs)
        txns = sum(num(r["Purchases"]) for r in rs)
        imps = sum(num(r["Impressions"]) for r in rs)
        clicks = sum(num(r["Link clicks"]) for r in rs)
        ad_ids = [r["Ad ID"] for r in sorted(rs, key=lambda r: -num(r["Amount spent (USD)"]))]
        twr = [tw[i] for i in ad_ids if i in tw]
        campaigns = sorted({r["Campaign name"] for r in rs if r.get("Campaign name")})
        adsets = sorted({r["Ad set name"] for r in rs if r.get("Ad set name")})
        top = max(rs, key=lambda r: num(r["Amount spent (USD)"]))

        tags = parse_pipe(top["Ad name"])
        status, convention = "Renamed — taxonomy in ad name", "renamed"
        if not tags:
            m = next((by_id[i] for i in ad_ids if i in by_id), None) or by_name.get(key)
            if m:
                tags = dict(m)
                status, convention = "Legacy name — tagged from MASTER workbook", "master"
            else:
                tags = {}
                status, convention = "Legacy name — untagged", "untagged"
                legacy = parse_ad_name(top["Ad name"], top.get("Campaign name"))
                ang = LEGACY_ANGLE.get(legacy.get("angle") or "", None)
                if not ang and re.search(r"(?:^|_)GUT(?:_|$)", top["Ad name"], re.I):
                    ang = "Gut"
                fmt = legacy.get("format")
                if ang or fmt:
                    tags = {"angle": ang, "format": fmt.title() if fmt else None,
                            "creative_no": legacy.get("creative_no")}
                    status, convention = "Legacy name — angle/format inferred from name", "inferred"
        tags["strategist"] = strategist_of(top["Ad name"], tags.get("strategist"))
        nr = parse_nr(key)
        if nr and not tags.get("format"):
            tags["format"] = nr["format"]

        camps = [parse_campaign(c) for c in campaigns]
        lr = [launch[i] for i in ad_ids if i in launch]
        first = sorted([t["first_day"] for t in lr if t.get("first_day")] or
                       [t["first_day"] for t in twr if t.get("first_day")])
        if first:
            dates = [first[0][2:4] + first[0][5:7] + first[0][8:10]]
        else:
            dates = sorted(d for d in [c["launch_date"] for c in camps] + [nr and nr["date"]] if d)
        camp = parse_campaign(top.get("Campaign name"))

        dd = defaultdict(lambda: [0.0] * 9)
        for i in ad_ids:
            for r in daily.get(i, []):
                v = dd[didx[r["date"]]]
                for j, f in enumerate(["spend", "rev", "orders", "nc_rev", "nc_orders",
                                       "new_visitors", "visitors", "impressions", "clicks"]):
                    v[j] += num(r[f])
        if daily:
            tot_d = [sum(v[j] for v in dd.values()) for j in range(9)]
            spend, imps, clicks = tot_d[0], tot_d[7], tot_d[8]
        meta_rev, meta_txns = rev, txns
        if daily:
            rev, txns, nc_rev, nc_txns, new_vis, vis = tot_d[1], tot_d[2], tot_d[3], tot_d[4], tot_d[5], tot_d[6]
        else:
            if tw:
                rev = sum(num(t["pixel_rev"]) for t in twr)
                txns = sum(num(t["pixel_orders"]) for t in twr)
            nc_rev = sum(num(t["nc_rev"]) for t in twr)
            nc_txns = sum(num(t["nc_orders"]) for t in twr)
            new_vis = sum(num(t["new_visitors"]) for t in twr)
            vis = sum(num(t["visitors"]) for t in twr)
        metrics = {
            "spend": round(spend, 2), "rev": round(rev, 2), "txns": txns,
            "pixel_rev": round(rev, 2), "pixel_txns": txns,
            "meta_rev": round(meta_rev, 2), "meta_txns": meta_txns,
            "nc_rev": round(nc_rev, 2), "nc_txns": nc_txns,
            "ncroas": round(nc_rev / spend, 4) if (tw and spend) else None,
            "nccpa": round(spend / nc_txns, 2) if nc_txns else None,
            "new_visitors": new_vis, "visitors": vis,
            "pct_new_visitors": round(new_vis / vis * 100, 2) if vis else None,
            "impressions": imps, "clicks": clicks,
        }
        metrics["roas"] = round(rev / spend, 4) if spend else 0
        metrics["pixel_roas"] = metrics["roas"]
        metrics["meta_roas"] = round(meta_rev / spend, 4) if spend else 0
        metrics["pct_new"] = round(nc_txns / txns * 100, 2) if (tw and txns) else None
        metrics["aov"] = round(rev / txns, 2) if txns else None
        metrics["cpa"] = round(spend / txns, 4) if txns else None
        metrics["cpm"] = round(spend / imps * 1000, 4) if imps else 0
        metrics["cpc"] = round(spend / clicks, 4) if clicks else None
        metrics["ctr"] = round(clicks / imps * 100, 4) if imps else None
        if lr:
            s14 = sum(num(t["spend_d14"]) for t in lr)
            n14 = sum(num(t["nc_rev_d14"]) for t in lr)
            metrics["spend_d14"] = round(s14, 2)
            metrics["nc_rev_d14"] = round(n14, 2)
            metrics["ncroas_d14"] = round(n14 / s14, 4) if s14 else None

        wk = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
        for i in ad_ids:
            for r in weekly.get(i, []):
                v = wk[widx[r["week"]]]
                v[0] += num(r["spend"]); v[1] += num(r["rev"]); v[2] += num(r["nc_rev"]); v[3] += num(r["nc_orders"])
        image = next((t["image_url"] for t in lr if t.get("image_url")), None)
        video = next((VIDEOS[i] for i in ad_ids if VIDEOS.get(i)), None)

        tags["awareness_stage"] = norm_awareness(tags.get("awareness_stage"))
        funnel = (nr and nr["funnel"]) or FUNNEL_OF.get(tags.get("awareness_stage"))
        acct = (top.get("Account ID") or ACCOUNT).strip() or ACCOUNT
        rec = {
            "ad_name": key,
            "creative_key": creative_key(key, parse_ad_name(key).get("dedup_key")),
            "new_ad_name": key if convention == "renamed" else None,
            **{k: tags.get(k) for k in TAXONOMY + EXTRA},
            "funnel": funnel,
            "naming_status": status, "reviewed": convention != "untagged",
            "convention": convention,
            "campaign": top.get("Campaign name"), "adset": top.get("Ad set name"),
            "campaigns": campaigns, "adsets": adsets, "meta_ad_count": len(rs),
            "buying_type": camp["buying_type"], "batch": camp["batch"],
            "attribution_window": camp["attribution_window"], "geo": camp["geo"],
            "date": dates[0] if dates else None,
            "launch_date": (f"20{dates[0][:2]}-{dates[0][2:4]}-{dates[0][4:]}" if dates else None),
            "meta_ad_ids": ad_ids, "metrics": metrics,
            "wk": [[k, round(v[0], 2), round(v[1], 2), round(v[2], 2), v[3]] for k, v in sorted(wk.items())],
            # [dayIdx, spend, rev, orders, nc_rev, nc_orders, new_visitors, visitors, impressions, clicks]
            "dd": [[k] + [round(x, 2) for x in v] for k, v in sorted(dd.items())],
            "ad_account": acct,
            "thumbnail_candidates": ([image] if image else []) + [f"{THUMB_CDN}/{acct}/{i}.jpg" for i in ad_ids[:2]],
            "thumbnail_url": image or f"{THUMB_CDN}/{acct}/{ad_ids[0]}.jpg",
            "preview_link": ads_manager_url(acct, ad_ids[0]),
            "video_url": video,
        }
        ads.append(rec)

    # One spelling per value: names written in caps or with different spacing
    # ("BROLL + VO", "Broll + Vo") take the spelling with the most spend.
    for k in TAXONOMY[1:] + EXTRA:
        best = defaultdict(Counter)
        for a in ads:
            if a.get(k):
                best[re.sub(r"\W+", "", a[k].lower())][a[k]] += a["metrics"]["spend"] + (1e9 if a["convention"] == "renamed" else 0)
        canon = {sk: c.most_common(1)[0][0] for sk, c in best.items()}
        for a in ads:
            if a.get(k):
                a[k] = canon[re.sub(r"\W+", "", a[k].lower())]

    # Naming taxonomy v1: transcript-based tags override the free-text name slots.
    import taxonomy_v1
    taxonomy_v1.apply(ads)

    # Launch status relative to the reporting window: carry-over creatives were
    # already spending before it started; immature ones launched too recently to
    # have had a fair chance to scale. Both are excluded from launch win rates.
    start_yy = starts[0][2:4] + starts[0][5:7] + starts[0][8:10]
    end_dt = datetime.strptime(ends[-1], "%Y-%m-%d")
    for a in ads:
        d = a["date"]
        a["carry_over"] = bool(d and d < start_yy)
        a["mature"] = bool(d and (end_dt - datetime.strptime("20" + d, "%Y%m%d")).days >= MATURE_DAYS)
        a["launch_status"] = ("Carry-over (live before window)" if a["carry_over"] else
                              "Launched in window" if a["mature"] else
                              f"Too new (< {MATURE_DAYS} days)")

    ads = [a for a in ads if a["metrics"]["spend"] > 0 or a["metrics"]["rev"] > 0]
    ads.sort(key=lambda a: -a["metrics"]["spend"])
    for i, a in enumerate(ads, 1):
        a["spend_rank"] = i

    n_ren = sum(1 for a in ads if a["convention"] == "renamed")
    tot = sum(a["metrics"]["spend"] for a in ads) or 1
    s_ren = sum(a["metrics"]["spend"] for a in ads if a["convention"] == "renamed")
    s_tag = sum(a["metrics"]["spend"] for a in ads if a["convention"] != "untagged")
    tot_rev = sum(a["metrics"]["rev"] for a in ads)
    tot_nc = sum(a["metrics"]["nc_rev"] for a in ads)
    acct_spend = {}
    for a in ads:
        acct_spend[a["ad_account"]] = round(acct_spend.get(a["ad_account"], 0) + (a["metrics"].get("spend") or 0), 2)
    return {
        "weeks": weeks,
        "days": days,
        "mature_days": MATURE_DAYS,
        "baseline": {"roas": round(tot_rev / tot, 4), "ncroas": round(tot_nc / tot, 4)},
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "period": {"start": starts[0], "end": ends[-1]},
        "source": ("triple-whale-sql-api" if csv_path.name == "meta_ads.csv" else f"meta-ads-manager-export:{csv_path.name}"),
        "shop": "18b070.myshopify.com",
        "has_nc": bool(tw),
        "attribution": ({"primary": "Triple Whale Pixel Joined · Triple Attribution · 7-day",
                         "secondary": f"New-customer (NCROAS / NCCPA); Meta-reported ({attribution}) kept as meta_rev",
                         "window": "7 days"} if tw else
                        {"primary": f"Meta Ads Manager · {attribution}",
                         "secondary": None, "window": attribution}),
        "ad_accounts": sorted({a["ad_account"] for a in ads}),
        "account_spend": acct_spend,
        "scope_note": (
            f"Every ad that spent in the Natural Rems ad accounts ({len({a['ad_account'] for a in ads})} with spend), {starts[0]} → {ends[-1]}, rolled up to "
            f"{len(ads):,} creatives. {n_ren:,} carry the new taxonomy in their name "
            f"({s_ren/tot:.0%} of spend); legacy names are tagged from the MASTER "
            "workbook or, failing that, angle/format are inferred from the old name "
            f"({s_tag/tot:.0%} of spend tagged in total); the rest shows as (untagged). "
            + ("Revenue, ROAS and new-customer figures are Triple Whale (Triple Attribution, "
               "7-day); launch date = the ad's first spend day ever. Launch win rates count "
               f"only creatives launched in the window and at least {MATURE_DAYS} days old." if tw else
               "Revenue and ROAS are Meta-attributed; Triple Whale new-customer metrics "
               "are not in this export.")
        ),
        "ad_count": len(ads),
        "ads": ads,
    }

def build_attribution(meta_csv, daily_path, launch_path, days):
    """Campaign > ad set > ad tree with per-day numbers for the Attribution tab
    (same shape as the Bloom & Bond dashboard's manifest.attr).

    Ad dd rows: [dayIdx, spend, meta_rev, meta_orders, px_rev, px_orders, imps, clk,
                 nc_rev, nc_orders, lpv, view, atc, ic, new_visitors, visitors] (no Meta connection, so the
    funnel slots stay 0). Status: spent on either of the last two days of data."""
    if not daily_path or not daily_path.exists() or not days:
        return None
    didx = {d: i for i, d in enumerate(days)}
    per = defaultdict(dict)
    for r in load_semi(daily_path, ["ad_id", "date", "spend", "rev", "orders", "nc_rev",
                                    "nc_orders", "new_visitors", "visitors", "impressions", "clicks"]):
        if r["date"] in didx:
            per[r["ad_id"]][didx[r["date"]]] = [num(r["spend"]), 0.0, 0.0, num(r["rev"]), num(r["orders"]),
                                                num(r["impressions"]), num(r["clicks"]), num(r["nc_rev"]), num(r["nc_orders"]),
                                                num(r["new_visitors"]), num(r["visitors"])]
    mp = daily_path.parent / "tw_daily_meta.csv"
    for r in load_semi(mp, ["ad_id", "date", "meta_rev", "meta_orders"]):
        if r["date"] in didx:
            row = per[r["ad_id"]].setdefault(didx[r["date"]], [0.0] * 11)
            row[1], row[2] = num(r["meta_rev"]), num(r["meta_orders"])
    info = {}
    for r in csv.DictReader(open(meta_csv, encoding="utf-8-sig")):
        if r.get("Ad ID"):
            info[r["Ad ID"]] = r
    img = {r["ad_id"]: r.get("image_url") or "" for r in load_semi(launch_path, ["ad_id", "first_day", "spend_d14",
                                                                                  "rev_d14", "nc_rev_d14", "image_url"])}
    last = {len(days) - 1, len(days) - 2}
    tw_ids = {}
    for r in load_semi(daily_path.parent / "tw_ids.csv", ["ad_id", "campaign_id", "adset_id"]):
        tw_ids[r["ad_id"]] = (r["campaign_id"] if r["campaign_id"] not in ("", "0") else "",
                              r["adset_id"] if r["adset_id"] not in ("", "0") else "")
    camps, sets, out_ads = {}, {}, []
    for ad_id, dd_ in per.items():
        r = info.get(ad_id, {})
        cname = r.get("Campaign name") or "(no campaign)"
        sname = r.get("Ad set name") or "(no ad set)"
        acct = (r.get("Account ID") or "").replace("act_", "")
        cid, sid = tw_ids.get(ad_id, ("", ""))
        ck = cid or f"{acct}|{cname}"
        if ck not in camps:
            camps[ck] = [len(camps), ck, cname, "", None, None, cid]
        sk = sid or f"{ck}|{sname}"
        if sk not in sets:
            sets[sk] = [len(sets), sk, sname, camps[ck][0], "", None, None, sid]
        dd = []
        for k in sorted(dd_):
            row = dd_[k][:9] + [0, 0, 0, 0] + dd_[k][9:]
            if any(row):
                dd.append([k] + [round(x, 2) if x != int(x) else int(x) for x in row])
        if not dd:
            continue
        status = "SPENDING" if any(x[0] in last and x[1] > 0 for x in dd) else "IDLE"
        out_ads.append([ad_id, r.get("Ad name") or ad_id, sets[sk][0], status, acct, dd, img.get(ad_id, ""),
                        VIDEOS.get(ad_id, "")])
    return {
        "campaigns": [v[1:] for v in sorted(camps.values())],
        "adsets": [v[1:] for v in sorted(sets.values())],
        "ads": out_ads, "has_funnel": False, "has_budgets": False, "meta_api": False,
        "tw_label": "Triple Whale pixel, Triple Attribution, 7-day",
        "note": "Meta-reported numbers come through Triple Whale.",
        "fields": ["spend", "meta_rev", "meta_conv", "px_rev", "px_orders", "imps", "clk", "nc_rev", "nc_orders",
                   "lpv", "view", "atc", "ic", "nv", "vis"],
    }


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--dump-master":
        by_id, by_name = load_master(pathlib.Path(sys.argv[2]))
        pathlib.Path(sys.argv[3]).write_text(json.dumps({"by_id": by_id, "by_name": by_name}, indent=0))
        return print(f"{len(by_id)} ids, {len(by_name)} names")
    if len(sys.argv) < 2:
        sys.exit("usage: build_from_meta_csv.py <meta.csv> [MASTER.xlsx] [tw_ads.csv] "
                 "[tw_launch_d14.csv] [tw_weekly.csv]")
    src = pathlib.Path(sys.argv[1])
    vp = src.parent / "tw_video.json"
    if vp.exists():
        VIDEOS.update(json.loads(vp.read_text()))
    master = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else None
    twp = pathlib.Path(sys.argv[3]) if len(sys.argv) > 3 else None
    lp = pathlib.Path(sys.argv[4]) if len(sys.argv) > 4 else None
    wp = pathlib.Path(sys.argv[5]) if len(sys.argv) > 5 else None
    dp = pathlib.Path(sys.argv[6]) if len(sys.argv) > 6 else None
    root = pathlib.Path(__file__).resolve().parent.parent
    out = root / "public" / "data"
    (out / "history").mkdir(parents=True, exist_ok=True)

    m = build(src, master, twp, lp, wp, dp)
    m["attr"] = build_attribution(src, dp, lp, m.get("days") or [])
    (out / "latest.json").write_text(json.dumps(m, separators=(",", ":"), default=str))
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M")
    with gzip.open(out / "history" / f"{stamp}.json.gz", "wt") as f:
        json.dump(m, f, separators=(",", ":"), default=str)

    ads = m["ads"]
    n = len(ads)
    spend = sum(a["metrics"]["spend"] for a in ads)
    rev = sum(a["metrics"]["rev"] for a in ads)
    print(f"{n} creatives · {m['period']['start']} → {m['period']['end']}")
    print(f"spend ${spend:,.0f} · rev ${rev:,.0f} · ROAS {rev/spend:.2f}x")
    if m["has_nc"]:
        nc = sum(a["metrics"]["nc_rev"] for a in ads)
        meta = sum(a["metrics"]["meta_rev"] for a in ads)
        nv = sum(a["metrics"]["new_visitors"] for a in ads); v = sum(a["metrics"]["visitors"] for a in ads)
        matched = sum(a["metrics"]["spend"] for a in ads if a["metrics"]["visitors"] or a["metrics"]["rev"])
        print(f"NC rev ${nc:,.0f} (NCROAS {nc/spend:.2f}x) · Meta rev ${meta:,.0f} · new visitors {nv/v:.1%}"
              f" · spend with TW data {matched/spend:.1%}")
    for c in ("renamed", "master", "inferred", "untagged"):
        s = sum(a["metrics"]["spend"] for a in ads if a["convention"] == c)
        print(f"  {c:<9} {sum(1 for a in ads if a['convention']==c):>5} creatives  ${s:>12,.0f}  {s/spend:5.1%}")
    print("dimension coverage (by spend):")
    for d in TAXONOMY + EXTRA + ["date"]:
        s = sum(a["metrics"]["spend"] for a in ads if a.get(d))
        print(f"  {d:<16} {s/spend:5.1%}")


if __name__ == "__main__":
    main()
