"""Unit tests for the Open Data Contract Standard (ODCS v3.2.0) exporter."""

from pathlib import Path

import pandas as pd
import yaml

from data_governance_mcp.core.odcs_exporter import ODCSExporter
from data_governance_mcp.server import export_odcs_contract


def test_odcs_exporter_schema_quality_and_context():
    df = pd.DataFrame({
        "furnace_id": ["FURN-01", "FURN-02", "FURN-03", "FURN-04", "FURN-05"],
        "operator_email": [
            "a@plant.com",
            "b@plant.com",
            "c@plant.com",
            "d@plant.com",
            "e@plant.com",
        ],
        "melt_temp_c": [740.0, 745.2, 742.8, 748.1, 743.5],
        "operating_phase": ["MELTING", "HOLDING", "MELTING", "TAPPING", "HOLDING"],
        "reading_date": ["2026-03-01", "2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05"],
    })

    raw_yaml = ODCSExporter.generate_odcs_yaml(df, contract_name="furnace_telemetry")
    parsed = yaml.safe_load(raw_yaml)

    # Top-level ODCS v3.2.0 compliance
    assert parsed["apiVersion"] == "v3.2.0"
    assert parsed["kind"] == "DataContract"
    assert parsed["name"] == "furnace_telemetry"
    assert parsed["status"] == "draft"
    assert len(parsed["id"]) == 36

    # Deterministic contract ID across identical runs
    parsed_again = yaml.safe_load(ODCSExporter.generate_odcs_yaml(df, contract_name="furnace_telemetry"))
    assert parsed["id"] == parsed_again["id"]

    # Schema properties, types, primary key, and PII classification
    table = parsed["schema"][0]
    props = {p["name"]: p for p in table["properties"]}
    assert props["furnace_id"]["primaryKey"] is True
    assert props["furnace_id"]["primaryKeyPosition"] == 1
    assert props["melt_temp_c"]["logicalType"] == "number"
    assert props["reading_date"]["logicalType"] == "date"
    assert props["operator_email"]["classification"] == "restricted"
    assert props["operator_email"]["criticalDataElement"] is True
    assert props["operating_phase"]["classification"] == "internal"

    # Quality rules across DAMA dimensions
    check_ids = {q["id"] for q in table["quality"]}
    assert "completeness_furnace_id_not_null" in check_ids
    assert "uniqueness_furnace_id_pk" in check_ids
    assert "validity_melt_temp_c_non_negative" in check_ids
    assert "accuracy_melt_temp_c_iqr_bounds" in check_ids
    assert "consistency_operating_phase_allowed_values" in check_ids

    # AI Context constraints explicitly linking quality checks & PII governance
    constraint_ids = {c["id"] for c in parsed["context"]["constraints"]}
    assert "quality_gate_before_aggregation" in constraint_ids
    assert "pii_redaction_required" in constraint_ids


def test_export_odcs_contract_mcp_tool(tmp_path: Path):
    csv_path = tmp_path / "orders.csv"
    pd.DataFrame({
        "order_id": [1, 2, 3],
        "amount": [12.5, 45.0, 18.25],
        "status": ["PAID", "OPEN", "PAID"],
    }).to_csv(csv_path, index=False)

    out_yaml = tmp_path / "orders.odcs.yaml"
    res = export_odcs_contract(str(csv_path), contract_name="orders_contract", output_yaml_path=str(out_yaml))

    parsed = yaml.safe_load(res)
    assert parsed["apiVersion"] == "v3.2.0"
    assert parsed["name"] == "orders_contract"
    assert out_yaml.exists()
    assert yaml.safe_load(out_yaml.read_text(encoding="utf-8"))["id"] == parsed["id"]
