"""Generate a local synthetic preview, never collecting or publishing."""
from datetime import timedelta
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import collector
import build_data

for name in ("db.sqlite", "db.sqlite-wal", "db.sqlite-shm", "web/data.json", "web/data.mobile.json"):
    if (ROOT / name).exists() or (ROOT / name).is_symlink():
        raise SystemExit(f"Existing runtime file: {name}. Use a clean review clone.")
collector.init_db()
now = collector.now_jst()
end = (now + timedelta(days=2)).isoformat()
raw = {
    "auctionId": "m1000000000", "title": "【架空】ティファニー オープンハート 13号",
    "price": 3500, "buyNowPrice": 7800, "bidCount": 2, "leftTime": 172800,
    "endTime": end, "imageUrl": "", "isFreeShipping": False,
    "currentPriceShippingFee": 520, "itemCondition": "USED20",
    "isFleamarketItem": False, "seller": {"type": "AUC_CONSUMER", "isStore": False},
}
item = collector._item_from_json(raw, "動作確認用")
if item is None:
    raise SystemExit("Fixture did not parse")
item["url"] = "https://example.invalid/fixture"
with collector.get_db() as db:
    collector.upsert(db, item, now.isoformat(), end)
if build_data.build() != 1:
    raise SystemExit("Expected exactly one synthetic row")
