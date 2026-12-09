"""收带公报：登记单语母带，馆内实收回读，并出刊经小单元抑制的统计公报。

每盘母带只有一种语言（单语盘）。库房按台站和语种登记实收盘；馆内回读直接
给出真实盘数。编辑圈选台站申请刊登，公报同时给出每站总数（库房留位）和各
语种数（译组开工）。

抑制规则（防止同批各期对照反推）：
- 某站某语种实收盘数不足抑制阈值（3 盘）时，该语种数不予刊登。
- 若某站只有一个被抑制语种，该站总数也一并抑制：否则用总数减去已刊登语种数
  即可反推出这个唯一未刊登的数（再登一期就会泄底）。
- 至少有两个被抑制语种时，任一语种仍有两种以上可能盘数，总数照常刊登。
馆内回读与同批对照动作面向内部，始终保留实收盘数，不做抑制。
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import releases

# 不足该盘数的语种单元不予刊登。
SUPPRESSION_THRESHOLD = 3
# 一次申请最多圈选的台站数。
MAX_STATIONS = 32
# 单盘登记请求最多携带的母带数。
MAX_TAPES = 200


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS intake_batches (
        batch TEXT PRIMARY KEY, issue INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS tape_intakes (
        batch TEXT NOT NULL REFERENCES intake_batches(batch), issue INTEGER NOT NULL,
        station TEXT NOT NULL, language TEXT NOT NULL, tape TEXT NOT NULL,
        PRIMARY KEY(batch,issue,station,language,tape)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS tape_intake_lookup ON tape_intakes(batch,issue,station,language)")
    db.execute("""CREATE TABLE IF NOT EXISTS intake_gazettes (
        batch TEXT NOT NULL REFERENCES intake_batches(batch), issue INTEGER NOT NULL,
        station TEXT NOT NULL, request_digest TEXT NOT NULL, total INTEGER NOT NULL,
        total_suppressed INTEGER NOT NULL, language_counts TEXT NOT NULL,
        suppressed_languages TEXT NOT NULL, gazette TEXT NOT NULL,
        PRIMARY KEY(batch,issue,station)
    )""")


def _batch_issue(data):
    return releases.key(data["batch"]), releases.integer(data["issue"], 1)


def _ensure_batch(db, batch, issue):
    """登记批次，并把同一批次的各期约束在连续递增的期号上。"""
    row = db.execute("SELECT issue FROM intake_batches WHERE batch=?", (batch,)).fetchone()
    if row is None:
        db.execute("INSERT INTO intake_batches VALUES(?,?,CURRENT_TIMESTAMP)", (batch, issue))
        return
    if issue < row["issue"]:
        raise ValueError("Batch issue numbers must advance in order")
    if issue > row["issue"] + 1:
        raise ValueError("Batch issue numbers must advance in order")
    if issue == row["issue"] + 1:
        db.execute("UPDATE intake_batches SET issue=? WHERE batch=?", (issue, batch))


def _language(value):
    language = releases.key(value)
    if len(language) > 16:
        raise ValueError("Language identifier is too long")
    return language


def _counts(db, batch, issue, stations):
    """按台站、语种汇总实收盘数，未出现的语种盘数为 0。"""
    result = {station: {} for station in stations}
    rows = db.execute("""SELECT station, language, count(*) AS count FROM tape_intakes
                         WHERE batch=? AND issue=? AND station IN ({})
                         GROUP BY station, language""".format(
        ",".join("?" for _ in stations)), (batch, issue, *stations)).fetchall()
    for row in rows:
        result[row["station"]][row["language"]] = row["count"]
    return result


def suppress(per_language):
    """返回 (可刊登语种数, 被抑制语种, 总数是否抑制)。

    盘数低于阈值的语种一律抑制；当且仅当只有一个被抑制语种时，再抑制该站
    总数，避免唯一缺失值被总数减去已刊登值反推。
    """
    hidden = sorted(language for language, count in per_language.items()
                    if count < SUPPRESSION_THRESHOLD)
    published = {language: count for language, count in sorted(per_language.items())
                 if count >= SUPPRESSION_THRESHOLD}
    return published, hidden, len(hidden) == 1


def register_tapes(db, data):
    """登记一批单语母带：每盘一行，重复登记同盘不重复计数。"""
    releases.fields(data, ("batch", "issue", "tapes"))
    batch, issue = _batch_issue(data)
    tapes = data["tapes"]
    if not isinstance(tapes, list) or not 1 <= len(tapes) <= MAX_TAPES:
        raise ValueError(f"Register between one and {MAX_TAPES} tapes")
    _ensure_batch(db, batch, issue)
    accepted, duplicates, seen = [], [], set()
    for offset, tape in enumerate(tapes, 1):
        if not isinstance(tape, dict):
            raise ValueError("Each tape needs an object")
        releases.fields(tape, ("station", "language", "tape"))
        station = releases.key(tape["station"])
        language, name = _language(tape["language"]), releases.key(tape["tape"])
        identity = (station, language, name)
        if identity in seen:
            raise ValueError("The same tape appears twice in one request")
        seen.add(identity)
        inserted = db.execute("INSERT OR IGNORE INTO tape_intakes VALUES(?,?,?,?,?)",
                              (batch, issue, station, language, name)).rowcount
        (accepted if inserted else duplicates).append(offset)
    return {"batch": batch, "issue": issue, "accepted": len(accepted), "duplicates": len(duplicates),
            "registered": len(accepted) + len(duplicates)}


def _stations(data):
    raw = data["stations"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STATIONS:
        raise ValueError(f"Select between one and {MAX_STATIONS} stations")
    stations = sorted({releases.key(station) for station in raw})
    if len(stations) != len(raw):
        raise ValueError("Duplicate stations in the request")
    return stations


def publish_gazette(db, data):
    """圈选台站出刊：同批同期同台站只开一次单，重复申请直接返回原公报。

    公报内容由该站该期的实收盘数唯一确定，因此不同编辑对同一台站集的并发
    申请收敛到同一份公报；同一 Idempotency-Key 搭配不同载荷的冲突由应用层
    的回执机制拦截。
    """
    releases.fields(data, ("batch", "issue", "stations"))
    batch, issue = _batch_issue(data)
    _ensure_batch(db, batch, issue)
    stations = _stations(data)
    digest = payload_hash(data)
    entries, created, replayed = [], 0, 0
    for station in stations:
        previous = db.execute("SELECT * FROM intake_gazettes WHERE batch=? AND issue=? AND station=?",
                              (batch, issue, station)).fetchone()
        if previous:
            replayed += 1
            entries.append(json.loads(previous["gazette"]))
            continue
        per_language = _counts(db, batch, issue, [station])[station]
        published_counts, hidden, total_suppressed = suppress(per_language)
        total = sum(per_language.values())
        entry = {
            "batch": batch, "issue": issue, "station": station,
            "total": None if total_suppressed else total,
            "total_suppressed": total_suppressed,
            "language_counts": published_counts,
            "suppressed_languages": hidden,
        }
        db.execute("INSERT INTO intake_gazettes VALUES(?,?,?,?,?,?,?,?,?)",
                   (batch, issue, station, digest, total, int(total_suppressed),
                    encode(published_counts), encode(hidden), encode(entry)))
        created += 1
        entries.append(entry)
    return {"batch": batch, "issue": issue, "stations": entries,
            "created": created, "replayed": replayed}


def read_intake_totals(db, data):
    """馆内回读：按台站和语种给出实收盘数，不做任何抑制。"""
    releases.fields(data, ("batch", "issue", "stations"))
    batch, issue = _batch_issue(data)
    stations = _stations(data)
    actual = _counts(db, batch, issue, stations)
    return {"batch": batch, "issue": issue, "internal": True, "stations": [
        {"station": station, "total": sum(counts.values()),
         "language_counts": dict(sorted(counts.items()))}
        for station, counts in actual.items()]}


def read_gazette(db, data):
    """读取已刊出的公报；未出刊的台站不会被补算，避免绕过刊登流程。"""
    releases.fields(data, ("batch", "issue", "stations"))
    batch, issue = _batch_issue(data)
    stations = _stations(data)
    rows = db.execute("""SELECT gazette FROM intake_gazettes
                         WHERE batch=? AND issue=? AND station IN ({})
                         ORDER BY station""".format(",".join("?" for _ in stations)),
                      (batch, issue, *stations)).fetchall()
    found = {entry["station"]: entry for entry in (json.loads(row["gazette"]) for row in rows)}
    missing = [station for station in stations if station not in found]
    if missing:
        raise ServiceError(404, "gazette_unknown",
                           "No published gazette for stations: " + ",".join(missing))
    return {"batch": batch, "issue": issue, "stations": [found[station] for station in stations]}


def compare_batch_issues(db, data):
    """同批各期对照（内部）：并排列出实收盘数、刊出数与抑制痕迹。"""
    releases.fields(data, ("batch",), ("stations", "limit"))
    batch = releases.key(data["batch"])
    head = db.execute("SELECT * FROM intake_batches WHERE batch=?", (batch,)).fetchone()
    if head is None:
        raise ServiceError(404, "batch_unknown", "Intake batch is unavailable")
    limit = releases.integer(data.get("limit", 12), 1, 50)
    issues = [row["issue"] for row in db.execute(
        "SELECT DISTINCT issue FROM tape_intakes WHERE batch=? ORDER BY issue DESC LIMIT ?", (batch, limit))]
    wanted = _stations(data) if "stations" in data else [
        row["station"] for row in db.execute(
            "SELECT DISTINCT station FROM tape_intakes WHERE batch=? ORDER BY station", (batch,))]
    gazettes = {(row["issue"], row["station"]): row for row in db.execute(
        "SELECT * FROM intake_gazettes WHERE batch=?", (batch,))}
    periods = []
    for issue in sorted(issues):
        actual = _counts(db, batch, issue, wanted)
        stations = []
        for station in wanted:
            counts = actual[station]
            published_counts, hidden, total_suppressed = suppress(counts)
            row = gazettes.get((issue, station))
            stations.append({
                "station": station,
                "actual_total": sum(counts.values()),
                "actual_language_counts": dict(sorted(counts.items())),
                "published": None if row is None else json.loads(row["gazette"]),
                "would_suppress_languages": hidden,
                "would_suppress_total": total_suppressed,
            })
        periods.append({"issue": issue, "stations": stations})
    return {"batch": batch, "head_issue": head["issue"], "internal": True, "periods": periods}
