"""Compact minute samples into hourly occupancy runs without bridging gaps."""

from datetime import datetime
import math


def archive_gpu_samples(connection, cutoff):
    connection.execute(
        "CREATE TABLE IF NOT EXISTS gpu_history_hourly ("
        "id INTEGER PRIMARY KEY, hour TEXT NOT NULL, ip TEXT NOT NULL, "
        "gpu_index TEXT NOT NULL, gpu_name TEXT NOT NULL, top_user TEXT NOT NULL, "
        "first_timestamp TEXT NOT NULL, last_timestamp TEXT NOT NULL, "
        "sample_count INTEGER NOT NULL, memory_used_sum REAL NOT NULL, "
        "memory_used_max REAL NOT NULL, memory_total_max REAL NOT NULL, "
        "utilization_sum REAL NOT NULL, utilization_max REAL NOT NULL, "
        "power_sum REAL NOT NULL, power_count INTEGER NOT NULL, power_max REAL)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_gpu_hourly_time "
        "ON gpu_history_hourly(last_timestamp)"
    )
    cursor = connection.execute(
        "SELECT timestamp,ip,gpu_index,gpu_name,memory_used,memory_total,"
        "utilization,power_draw,top_user FROM gpu_history WHERE timestamp<? "
        "ORDER BY ip,gpu_index,timestamp,rowid", (cutoff,)
    )
    run = None
    run_identity = None
    previous = None
    total = 0

    def number(value):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value >= 0 else None

    def save():
        if run is not None:
            connection.execute(
                "INSERT INTO gpu_history_hourly "
                "(hour,ip,gpu_index,gpu_name,top_user,first_timestamp,last_timestamp,"
                "sample_count,memory_used_sum,memory_used_max,memory_total_max,"
                "utilization_sum,utilization_max,power_sum,power_count,power_max) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(run.values())
            )

    for timestamp, ip, index, model, memory, capacity, utilization, power, user in cursor:
        # Invalid timestamps leave the whole transaction intact for inspection.
        sampled = (datetime.fromisoformat(timestamp) if len(timestamp) == 19 and timestamp[10] == " "
                   else datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S"))
        hour = sampled.isoformat(sep=" ", timespec="seconds")[:13] + ":00:00"
        identity = (hour, str(ip or ""), str(index or "0"), str(model or "GPU"), str(user or ""))
        if (run is None or identity != run_identity
                or (sampled - previous).total_seconds() > 130):
            save()
            run_identity = identity
            run = dict(zip(("hour", "ip", "gpu_index", "gpu_name", "top_user"), identity))
            run.update(first_timestamp=timestamp, last_timestamp=timestamp, sample_count=0,
                       memory_used_sum=0.0, memory_used_max=0.0, memory_total_max=0.0,
                       utilization_sum=0.0, utilization_max=0.0, power_sum=0.0,
                       power_count=0, power_max=None)
        previous = sampled
        memory = number(memory) or 0.0
        capacity = number(capacity) or 0.0
        utilization = number(utilization) or 0.0
        power = number(power)
        run["last_timestamp"] = timestamp
        run["sample_count"] += 1
        run["memory_used_sum"] += memory
        run["memory_used_max"] = max(run["memory_used_max"], memory)
        run["memory_total_max"] = max(run["memory_total_max"], capacity)
        run["utilization_sum"] += utilization
        run["utilization_max"] = max(run["utilization_max"], utilization)
        if power is not None:
            run["power_sum"] += power
            run["power_count"] += 1
            run["power_max"] = max(run["power_max"] or 0.0, power)
        total += 1
    save()
    return total
