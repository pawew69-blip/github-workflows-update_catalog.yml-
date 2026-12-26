import json
import sqlite3
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import requests
from PIL import Image

MAST_API_URL = "https://mast.stsci.edu/api/v0/invoke"
DB_PATH = Path("atlas_nieba.db")
OUTPUT_DIR = Path("dist")
THUMBS_DIR = OUTPUT_DIR / "thumbs"
HD_DIR = OUTPUT_DIR / "hd"
CDN_BASE_URL = "."

MISSIONS = ["JWST", "HST", "ROMAN"]
LIMIT_PER_MISSION = 30

THUMBS_DIR.mkdir(parents=True, exist_ok=True)
HD_DIR.mkdir(parents=True, exist_ok=True)


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observations (
            obs_id TEXT PRIMARY KEY,
            telescope TEXT NOT NULL,
            target_name TEXT NOT NULL,
            display_name_pl TEXT,
            ra REAL NOT NULL,
            dec REAL NOT NULL,
            instrument TEXT,
            filters TEXT,
            obs_date TEXT NOT NULL,
            source_jpeg_url TEXT NOT NULL,
            thumb_path TEXT,
            hd_path TEXT,
            summary_pl TEXT,
            is_published INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn


def mjd_to_iso_date(mjd: float) -> str:
    if not mjd:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    mjd_epoch = datetime(1858, 11, 17, tzinfo=timezone.utc)
    dt = mjd_epoch + timedelta(days=float(mjd))
    return dt.strftime("%Y-%m-%d")


def fetch_latest_from_mast(mission: str, limit: int = 30) -> list[dict]:
    payload = {
        "service": "Mast.Caom.Filtered",
        "format": "json",
        "params": {
            "columns": "obs_id,obs_collection,target_name,s_ra,s_dec,instrument_name,filters,t_max,jpegURL",
            "filters": [
                {"paramName": "obs_collection", "values": [mission]},
                {"paramName": "dataproduct_type", "values": ["image"]},
                {"paramName": "intentType", "values": ["science"]},
                {"paramName": "calib_level", "values": ["3"]},
            ],
        },
        "pagesize": limit * 3,
        "page": 1,
        "removenullcolumns": True,
    }
    resp = requests.post(MAST_API_URL, data={"request": json.dumps(payload)}, timeout=30)
    resp.raise_for_status()
    data = resp.json().get("data", [])
    valid = [
        row for row in data
        if row.get("jpegURL") and row.get("s_ra") is not None and row.get("s_dec") is not None
    ]
    valid.sort(key=lambda x: x.get("t_max") or 0, reverse=True)
    return valid[:limit]


def download_and_optimize_image(url: str, safe_id: str) -> tuple[str, str] | None:
    full_url = url if url.startswith("http") else f"https://mast.stsci.edu/api/v0.1/Download/file?uri={url}"
    try:
        r = requests.get(full_url, timeout=25)
        r.raise_for_status()
        img = Image.open(BytesIO(r.content)).convert("RGB")
    except Exception as e:
        print(f"  [BŁĄD] {safe_id}: {e}")
        return None

    hd_img = img.copy()
    hd_img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    hd_rel = f"hd/{safe_id}.webp"
    hd_img.save(OUTPUT_DIR / hd_rel, format="WEBP", quality=88, method=6)

    thumb_img = img.copy()
    thumb_img.thumbnail((400, 400), Image.Resampling.LANCZOS)
    thumb_rel = f"thumbs/{safe_id}.webp"
    thumb_img.save(OUTPUT_DIR / thumb_rel, format="WEBP", quality=80, method=6)

    return thumb_rel, hd_rel


def export_catalog_json(conn: sqlite3.Connection) -> None:
    cur = conn.execute("""
        SELECT obs_id, telescope, COALESCE(display_name_pl, target_name),
               ra, dec, instrument, filters, obs_date, thumb_path, hd_path, summary_pl
        FROM observations
        WHERE is_published = 1 AND thumb_path IS NOT NULL
        ORDER BY obs_date DESC
        LIMIT 150
    """)
    objects = []
    for row in cur.fetchall():
        objects.append({
            "id": row[0],
            "telescope": row[1],
            "name": row[2],
            "ra": round(row[3], 5),
            "dec": round(row[4], 5),
            "instrument": row[5] or "",
            "filters": row[6] or "",
            "obs_date": row[7],
            "thumb_url": f"{CDN_BASE_URL}/{row[8]}",
            "hd_url": f"{CDN_BASE_URL}/{row[9]}",
            "summary": row[10] or f"Obserwacja obiektu {row[2]} ({row[5] or 'instrument naukowy'})."
        })

    catalog = {
        "version": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(objects),
        "objects": objects,
    }
    out_file = OUTPUT_DIR / "catalog.json"
    out_file.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Wyeksportowano {len(objects)} obiektów do {out_file}")


def run_etl() -> None:
    conn = init_db()
    existing_ids = {row[0] for row in conn.execute("SELECT obs_id FROM observations")}

    for mission in MISSIONS:
        print(f"Pobieranie danych dla: {mission}...")
        try:
            records = fetch_latest_from_mast(mission, LIMIT_PER_MISSION)
        except Exception as e:
            print(f"  [BŁĄD API] {mission}: {e}")
            continue

        for rec in records:
            obs_id = rec["obs_id"]
            if obs_id in existing_ids:
                continue

            safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in obs_id)[:80]
            paths = download_and_optimize_image(rec["jpegURL"], safe_id)
            if not paths:
                continue

            thumb_rel, hd_rel = paths
            obs_date = mjd_to_iso_date(rec.get("t_max"))
            conn.execute("""
                INSERT OR IGNORE INTO observations
                (obs_id, telescope, target_name, ra, dec, instrument, filters, obs_date, source_jpeg_url, thumb_path, hd_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                obs_id, mission, rec.get("target_name", "Nieznany obiekt"),
                float(rec["s_ra"]), float(rec["s_dec"]),
                rec.get("instrument_name"), rec.get("filters"),
                obs_date, rec["jpegURL"], thumb_rel, hd_rel,
            ))
            existing_ids.add(obs_id)
            print(f"  + Dodano: {mission} | {rec.get('target_name')} ({obs_date})")
        conn.commit()

    export_catalog_json(conn)
    conn.close()


if __name__ == "__main__":
    run_etl()
