"""Generate project/sample_data/phantom_extended.sqlite3 with 20 diverse batches."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_DB = ROOT / "project" / "sample_data" / "phantom_sample.sqlite3"
DST_DB = ROOT / "project" / "sample_data" / "phantom_extended.sqlite3"

EVENTS = [
    "manufacturing",
    "quality_test",
    "packaging",
    "warehouse_in",
    "shipment",
    "distributor_receipt",
    "pharmacy_receipt",
    "sale",
]


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _add_batch(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    medicine_id: str,
    manufacturer_id: str,
    start_dt: datetime,
    is_fraud: int,
    fraud_type: str | None,
    scenario: str,
) -> None:
    prod_date = (start_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    exp_date = (start_dt + timedelta(days=730)).strftime("%Y-%m-%d")
    conn.execute(
        """
        INSERT INTO batches (
            batch_id, medicine_id, manufacturer_id, country_of_origin,
            production_date, expiry_date, quantity, serial_number, lot_number
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            batch_id,
            medicine_id,
            manufacturer_id,
            "KSA",
            prod_date,
            exp_date,
            5000,
            f"SN-{batch_id}",
            f"LOT-{manufacturer_id}-{prod_date}",
        ),
    )
    conn.execute(
        "INSERT INTO fraud_events (batch_id, is_fraud_ground_truth, fraud_type, in_ring) VALUES (?, ?, ?, ?)",
        (batch_id, is_fraud, fraud_type, 0),
    )

    prev_hash = _h(f"genesis-{batch_id}")
    tx_idx = 1
    ts = start_dt
    legs = [0, 1] if scenario == "custody_gap" else [0, 1, 2]
    for leg in legs:
        for ev in EVENTS:
            if scenario == "custody_gap" and leg == 1 and ev in {"shipment", "distributor_receipt"}:
                continue
            ts += timedelta(hours=8)
            temp = 20.5
            excursion_rate = 0.0
            excursion_time = 0.0
            dup_serial = 0
            seal_intact = 1
            qr_verified = 1
            rfid_scanned = 1

            if scenario == "duplicate_serial" and leg >= 1:
                dup_serial = 1
            elif scenario == "tampered_seal" and leg >= 1 and ev in {"shipment", "distributor_receipt", "pharmacy_receipt"}:
                seal_intact = 0
                qr_verified = 0
            elif scenario == "temp_excursion" and leg == 1:
                temp = 34.8
                excursion_rate = 0.45
                excursion_time = 16.0
            elif scenario == "custody_gap" and leg == 1:
                rfid_scanned = 0

            cur_hash = _h(f"{prev_hash}-{batch_id}-{leg}-{ev}")
            conn.execute(
                """
                INSERT INTO transactions (
                    batch_id, country, event_type, leg, timestamp, temperature, humidity,
                    gps_lat, gps_lng, qr_verified, rfid_scanned, seal_intact, weight,
                    door_open, battery_level, sensor_id, is_fraud_ground_truth, fraud_type,
                    is_masked, is_suspicious_genuine, is_fraud_detected, previous_hash,
                    current_hash, batch_tx_index, rolling_excursion_rate, duplicate_serial,
                    cumulative_excursion_time
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    "KSA",
                    ev,
                    leg,
                    ts.strftime("%Y-%m-%dT%H:%M:%S"),
                    temp,
                    50.0,
                    24.7136,
                    46.6753,
                    qr_verified,
                    rfid_scanned,
                    seal_intact,
                    10.2,
                    0,
                    85,
                    f"SENS_{leg}{tx_idx:02d}",
                    is_fraud,
                    fraud_type,
                    0,
                    1 if scenario in {"tampered_seal", "temp_excursion"} and not is_fraud else 0,
                    1 if is_fraud else 0,
                    prev_hash,
                    cur_hash,
                    tx_idx,
                    excursion_rate,
                    dup_serial,
                    excursion_time,
                ),
            )
            prev_hash = cur_hash
            tx_idx += 1


def main() -> None:
    if not SRC_DB.exists():
        raise FileNotFoundError(f"Source DB not found: {SRC_DB}")
    shutil.copy2(SRC_DB, DST_DB)

    with sqlite3.connect(DST_DB) as conn:
        meds = [r[0] for r in conn.execute("SELECT medicine_id FROM medicines ORDER BY medicine_id").fetchall()]
        mans = [
            r[0]
            for r in conn.execute(
                "SELECT entity_id FROM entities WHERE entity_type = 'manufacturer' ORDER BY entity_id"
            ).fetchall()
        ]
        if not mans:
            mans = [r[0] for r in conn.execute("SELECT entity_id FROM entities ORDER BY entity_id").fetchall()]

        specs = [
            ("BATCH_000201", 0, None, "clean"),
            ("BATCH_000202", 0, None, "clean"),
            ("BATCH_000203", 0, None, "clean"),
            ("BATCH_000204", 1, "counterfeit", "duplicate_serial"),
            ("BATCH_000205", 1, "counterfeit", "duplicate_serial"),
            ("BATCH_000206", 1, "counterfeit", "duplicate_serial"),
            ("BATCH_000207", 1, "tampering", "tampered_seal"),
            ("BATCH_000208", 1, "tampering", "tampered_seal"),
            ("BATCH_000209", 1, "cold_chain_breach", "temp_excursion"),
            ("BATCH_000210", 1, "cold_chain_breach", "temp_excursion"),
            ("BATCH_000211", 1, "diversion", "custody_gap"),
            ("BATCH_000212", 1, "diversion", "custody_gap"),
        ]

        base_dt = datetime(2025, 6, 1, 8, 0, 0)
        for idx, (bid, is_fraud, ftype, scenario) in enumerate(specs):
            _add_batch(
                conn,
                batch_id=bid,
                medicine_id=meds[idx % len(meds)],
                manufacturer_id=mans[idx % len(mans)],
                start_dt=base_dt + timedelta(days=idx * 5),
                is_fraud=is_fraud,
                fraud_type=ftype,
                scenario=scenario,
            )
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        print(f"Created {DST_DB} with {total} batches.")


if __name__ == "__main__":
    main()
