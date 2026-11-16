"""Naming taxonomy v1 (Nov 2026): Angle / Sub-Angle / Concept / ICP / Script tags
read from each ad's transcript, applied on top of whatever the ad name says.

data/taxonomy_v1.bin holds the tags, encrypted with DASHBOARD_PASSWORD (the repo
is public and the Concept names are the scripts' hooks):
  {"by_id": {meta_ad_id: tags}, "by_creative": {creative_key: tags}}

  python3 scripts/taxonomy_v1.py encrypt <plain.json>   # writes data/taxonomy_v1.bin

Ads with no v1 tags keep only a normalised Angle (old free-text sub-angles, concepts,
ICPs and scripts are cleared so breakdowns never mix the two vocabularies).
"""
import base64, hashlib, json, os, pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = ROOT / "data" / "taxonomy_v1.bin"
SALT = b"natural-rems-taxonomy/v1"
FIELDS = ["angle", "sub_angle", "concept", "icp", "script"]

# Old free-text angles -> v1 angle labels (for ads that have no transcript tags yet).
OLD_ANGLE = {
    "mucus": "Mucus", "sinus relief": "Mucus", "bad breath relief": "Mucus",
    "breathing support": "Mucus", "lung health": "Mucus",
    "joint": "Joint", "joint pain": "Joint",
    "heart health": "Heart",
    "testosterone": "Men's Vitality", "male vitality": "Men's Vitality", "sexual health": "Men's Vitality",
    "superfood": "Daily Nutrition",
    "gut": "Gut & Weight", "bloating": "Gut & Weight", "bloating relief": "Gut & Weight",
    "belly fat and bloating": "Gut & Weight", "belly fat reduction": "Gut & Weight",
    "weight loss": "Gut & Weight", "facial depuffing": "Gut & Weight",
    "offer": "Brand / Offer",
    "thyroid": "Thyroid", "kidney": "Kidney", "kidney support": "Kidney",
}


def _key(pw):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), SALT, 200_000, 32)


def _aes():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        import subprocess
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "cryptography"], check=True)
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM


def load():
    pw = os.environ.get("DASHBOARD_PASSWORD", "")
    if not BIN.exists() or not pw:
        print("taxonomy v1: " + ("no data/taxonomy_v1.bin" if not BIN.exists() else
                                 "DASHBOARD_PASSWORD not set") + " - skipped")
        return None
    blob = json.loads(BIN.read_text())
    raw = _aes()(_key(pw)).decrypt(base64.b64decode(blob["iv"]), base64.b64decode(blob["data"]), None)
    return json.loads(raw)


def apply(ads):
    tax = load()
    if not tax:
        return
    by_id, by_ck = tax["by_id"], tax["by_creative"]
    hit = {"transcript": 0.0, "same script": 0.0, "angle only": 0.0}
    for a in ads:
        t = next((by_id[str(i)] for i in a.get("meta_ad_ids") or [] if str(i) in by_id), None)
        src = "transcript"
        if not t and a.get("creative_key") in by_ck:
            t, src = by_ck[a["creative_key"]], "same script"
        if t:
            for k in FIELDS:
                a[k] = t.get(k) or (a.get(k) if k == "angle" else None)
        else:
            src = "angle only"
            old = (a.get("angle") or "").strip().lower()
            a["angle"] = OLD_ANGLE.get(old, a.get("angle"))
            for k in FIELDS[1:]:
                a[k] = None
        a["tax_v1"] = src
        hit[src] += a["metrics"]["spend"]
    tot = sum(hit.values()) or 1
    print("taxonomy v1: " + " · ".join(f"{k} {v / tot:.1%}" for k, v in hit.items()))


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "encrypt":
    pw = os.environ.get("DASHBOARD_PASSWORD") or sys.exit("set DASHBOARD_PASSWORD")
    iv = os.urandom(12)
    ct = _aes()(_key(pw)).encrypt(iv, pathlib.Path(sys.argv[2]).read_bytes(), None)
    BIN.write_text(json.dumps({"iv": base64.b64encode(iv).decode(), "data": base64.b64encode(ct).decode()}))
    print("wrote", BIN, BIN.stat().st_size, "bytes")
