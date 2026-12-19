"""Share exact drawing payloads inside the same transactional IQ database."""

import hashlib
import json


def initialize_assets(connection):
    connection.execute("CREATE TABLE IF NOT EXISTS iq_assets (digest TEXT PRIMARY KEY, content TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS iq_asset_refs (test_id INTEGER NOT NULL, "
        "path TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(test_id,path))")
    connection.execute("CREATE INDEX IF NOT EXISTS iq_asset_digest ON iq_asset_refs(digest)")


def store_answer(connection, test_id, answer):
    """Keep malformed/legacy answers verbatim and replace only large drawing strings."""
    answer = load_answer(connection, answer)
    try:
        payload = json.loads(answer)
    except (ValueError, TypeError):
        connection.execute("DELETE FROM iq_asset_refs WHERE test_id=?", (test_id,))
        return answer
    references = []

    def encode(value, path=()):
        if isinstance(value, dict):
            return {key: encode(item, (*path, key)) for key, item in value.items()}
        if isinstance(value, list):
            return [encode(item, (*path, index)) for index, item in enumerate(value)]
        if isinstance(value, str) and path and path[-1] in ("svg", "raw_output") and len(value) >= 512:
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            connection.execute("INSERT OR IGNORE INTO iq_assets VALUES (?,?)", (digest, value))
            references.append((test_id, json.dumps(path, ensure_ascii=False), digest))
            return {"$iq_asset": digest}
        return value

    encoded = encode(payload)
    connection.execute("DELETE FROM iq_asset_refs WHERE test_id=?", (test_id,))
    connection.executemany("INSERT INTO iq_asset_refs VALUES (?,?,?)", references)
    return json.dumps(encoded, ensure_ascii=False) if references else answer


def load_answer(connection, answer):
    if not answer or '"$iq_asset"' not in answer:
        return answer

    def decode(value):
        if isinstance(value, dict) and set(value) == {"$iq_asset"}:
            row = connection.execute("SELECT content FROM iq_assets WHERE digest=?", (value["$iq_asset"],)).fetchone()
            if row is None:
                raise ValueError("IQ 图片数据缺失，请检查历史数据库")
            return row[0]
        if isinstance(value, dict):
            return {key: decode(item) for key, item in value.items()}
        if isinstance(value, list):
            return [decode(item) for item in value]
        return value

    return json.dumps(decode(json.loads(answer)), ensure_ascii=False)


def remove_unused_assets(connection):
    """Run only within the transaction that removed or replaced references."""
    connection.execute(
        "DELETE FROM iq_assets WHERE NOT EXISTS "
        "(SELECT 1 FROM iq_asset_refs WHERE iq_asset_refs.digest=iq_assets.digest)")
