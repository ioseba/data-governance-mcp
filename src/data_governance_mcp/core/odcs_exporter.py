"""Open Data Contract Standard (ODCS v3.2.0) Contract Exporter.

Translates empirical DAMA-DMBOK quality audit findings and PII scans into a valid,
deterministic ODCS v3.2.0 Data Contract YAML including machine-readable `quality`
checks and AI-ready `context.constraints`.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pandas as pd
import yaml

from .dimensions import DataQualityEvaluator, QualityScorecard
from .pii_detector import PIIDetector, PIIScanResult


class ODCSExporter:
    """Generates Open Data Contract Standard (ODCS v3.2.0) YAML contracts from tabular datasets."""

    ODCS_VERSION = "v3.2.0"
    _NAMESPACE = uuid.UUID("7a4f0a8e-4c11-4f9b-9b2a-3f5c9c2d1e01")

    @staticmethod
    def _sanitize_identifier(name: str) -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", name.strip()).strip("_").lower()
        return cleaned or "dataset"

    @staticmethod
    def _infer_logical_type(series: pd.Series) -> str:
        if pd.api.types.is_bool_dtype(series):
            return "boolean"
        if pd.api.types.is_integer_dtype(series):
            return "integer"
        if pd.api.types.is_float_dtype(series) or pd.api.types.is_numeric_dtype(series):
            return "number"
        if pd.api.types.is_datetime64_any_dtype(series):
            return "timestamp"

        non_null = series.dropna().astype(str).head(50)
        if len(non_null) > 0:
            iso_date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
            iso_ts_re = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
            if non_null.str.match(iso_date_re).all():
                return "date"
            if non_null.str.match(iso_ts_re).all():
                return "timestamp"
        return "string"

    @classmethod
    def generate_odcs_dict(
        cls,
        df: pd.DataFrame,
        contract_name: str = "dataset_contract",
        table_name: str | None = None,
        scorecard: QualityScorecard | None = None,
        pii_report: PIIScanResult | None = None,
    ) -> dict[str, Any]:
        """Builds an ODCS v3.2.0 compliant dictionary for a DataFrame."""
        safe_name = cls._sanitize_identifier(contract_name)
        obj_name = cls._sanitize_identifier(table_name or safe_name)

        if scorecard is None:
            scorecard = DataQualityEvaluator(df, source_name=obj_name).evaluate_all()
        if pii_report is None:
            pii_report = PIIDetector.scan(df)

        pii_columns = set(pii_report.findings_by_column.keys())
        contract_seed = f"{safe_name}:{obj_name}:{','.join(str(c) for c in df.columns)}"
        contract_id = str(uuid.uuid5(cls._NAMESPACE, contract_seed))

        properties: list[dict[str, Any]] = []
        quality_checks: list[dict[str, Any]] = []
        blocking_check_ids: list[str] = []
        pk_position = 0
        row_count = len(df)

        for col in df.columns:
            col_name = str(col)
            series = df[col]
            null_count = int(series.isnull().sum())
            null_rate = float(series.isnull().mean()) if row_count > 0 else 0.0
            nunique = int(series.nunique(dropna=True))
            logical_type = cls._infer_logical_type(series)
            is_required = row_count > 0 and null_count == 0
            is_candidate_pk = (
                is_required
                and nunique == row_count
                and logical_type in ("string", "integer")
                and pk_position == 0
            )
            is_pii = col_name in pii_columns

            prop: dict[str, Any] = {
                "name": col_name,
                "logicalType": logical_type,
                "required": is_required,
                "unique": bool(row_count > 0 and nunique == row_count and null_count == 0),
                "classification": "restricted" if is_pii else "internal",
                "description": (
                    f"Inferred from empirical audit (dtype={series.dtype}, "
                    f"null_rate={round(null_rate * 100, 2)}%, unique={nunique})."
                ),
            }
            if is_candidate_pk:
                pk_position += 1
                prop["primaryKey"] = True
                prop["primaryKeyPosition"] = pk_position
            if is_pii:
                prop["criticalDataElement"] = True
            properties.append(prop)

            safe_col = cls._sanitize_identifier(col_name)

            # 1. Completeness rule for required columns
            if is_required:
                chk_id = f"completeness_{safe_col}_not_null"
                quality_checks.append(
                    {
                        "id": chk_id,
                        "type": "sql",
                        "dimension": "completeness",
                        "severity": "error",
                        "description": f"Mandatory column '{col_name}' must contain zero NULL values.",
                        "query": f"SELECT COUNT(*) FROM {{object}} WHERE {col_name} IS NULL",
                        "mustBe": 0,
                    }
                )
                blocking_check_ids.append(chk_id)

            # 2. Uniqueness rule for candidate primary keys
            if is_candidate_pk:
                chk_id = f"uniqueness_{safe_col}_pk"
                quality_checks.append(
                    {
                        "id": chk_id,
                        "type": "sql",
                        "dimension": "uniqueness",
                        "severity": "error",
                        "description": f"Candidate primary key '{col_name}' must have zero duplicate values.",
                        "query": (
                            f"SELECT COUNT(*) FROM (SELECT {col_name} FROM {{object}} "
                            f"GROUP BY {col_name} HAVING COUNT(*) > 1) dupes"
                        ),
                        "mustBe": 0,
                    }
                )
                blocking_check_ids.append(chk_id)

            # 3. Validity rule for non-negative numeric measures
            if logical_type in ("integer", "number") and not is_candidate_pk:
                non_null_num = pd.to_numeric(series, errors="coerce").dropna()
                if len(non_null_num) > 0:
                    if float(non_null_num.min()) >= 0.0:
                        chk_id = f"validity_{safe_col}_non_negative"
                        quality_checks.append(
                            {
                                "id": chk_id,
                                "type": "sql",
                                "dimension": "validity",
                                "severity": "error",
                                "description": f"Numeric column '{col_name}' must be non-negative (>= 0).",
                                "query": f"SELECT COUNT(*) FROM {{object}} WHERE {col_name} < 0",
                                "mustBe": 0,
                            }
                        )
                        blocking_check_ids.append(chk_id)

                    # 4. Accuracy / Precision Tukey 3x IQR extreme outlier check
                    q1 = float(non_null_num.quantile(0.25))
                    q3 = float(non_null_num.quantile(0.75))
                    iqr = q3 - q1
                    if iqr > 0:
                        upper = round(q3 + 3.0 * iqr, 4)
                        lower = round(q1 - 3.0 * iqr, 4)
                        quality_checks.append(
                            {
                                "id": f"accuracy_{safe_col}_iqr_bounds",
                                "type": "sql",
                                "dimension": "accuracy",
                                "severity": "warning",
                                "description": (
                                    f"Advisory statistical fence for '{col_name}' "
                                    f"based on 3x IQR [{lower}, {upper}]."
                                ),
                                "query": (
                                    f"SELECT COUNT(*) FROM {{object}} "
                                    f"WHERE {col_name} < {lower} OR {col_name} > {upper}"
                                ),
                                "mustBe": 0,
                            }
                        )

            # 5. Consistency rule for low-cardinality categorical enums
            if logical_type == "string" and not is_pii and 1 < nunique <= 8:
                vals = sorted(str(v) for v in series.dropna().unique().tolist())
                quoted = ", ".join("'" + v.replace("'", "''") + "'" for v in vals)
                quality_checks.append(
                    {
                        "id": f"consistency_{safe_col}_allowed_values",
                        "type": "sql",
                        "dimension": "consistency",
                        "severity": "warning",
                        "description": f"Column '{col_name}' should conform to canonical enum values.",
                        "query": (
                            f"SELECT COUNT(*) FROM {{object}} "
                            f"WHERE {col_name} IS NOT NULL AND {col_name} NOT IN ({quoted})"
                        ),
                        "mustBe": 0,
                    }
                )

        # Build AI-ready ODCS v3.2.0 `context` block linking quality gates to downstream interpretation
        constraints: list[dict[str, str]] = []
        if blocking_check_ids:
            checks_ref = ", ".join(blocking_check_ids[:8])
            constraints.append(
                {
                    "id": "quality_gate_before_aggregation",
                    "constraint": (
                        f"Do not report aggregate KPIs from '{obj_name}' as complete or authoritative "
                        f"if any blocking quality check ({checks_ref}) fails or has not been evaluated. "
                        "If valid denominator volume is zero, report derived ratios as undefined rather than 0%."
                    ),
                }
            )
        else:
            constraints.append(
                {
                    "id": "baseline_quality_caveat",
                    "constraint": (
                        f"Qualify analytical conclusions from '{obj_name}' with observed null rates "
                        f"(empirical DAMA-DMBOK baseline score: {scorecard.overall_score:.1f}/100)."
                    ),
                }
            )

        if pii_columns:
            cols_str = ", ".join(sorted(pii_columns))
            constraints.append(
                {
                    "id": "pii_redaction_required",
                    "constraint": (
                        f"Columns [{cols_str}] are classified as restricted PII ({pii_report.risk_level} risk). "
                        "Do not transmit raw values to external LLMs; apply pseudonymization or use a "
                        "privacy-safe synthetic twin."
                    ),
                }
            )

        contract: dict[str, Any] = {
            "apiVersion": cls.ODCS_VERSION,
            "kind": "DataContract",
            "id": contract_id,
            "version": "1.0.0",
            "name": safe_name,
            "status": "draft",
            "description": {
                "purpose": (
                    f"Auto-generated ODCS {cls.ODCS_VERSION} data contract for '{obj_name}' "
                    f"based on deterministic DAMA-DMBOK audit "
                    f"(score={scorecard.overall_score:.1f}/100, rows={row_count}, cols={len(df.columns)})."
                ),
                "limitations": (
                    "Quality thresholds and statistical bounds are inferred from the audited snapshot; "
                    "review domain tolerances before promoting status to 'active'."
                ),
            },
            "context": {
                "instructions": (
                    f"Dataset '{obj_name}' contains {row_count} records and {len(df.columns)} columns. "
                    "Evaluate blocking `schema[].quality` checks before computing downstream metrics."
                ),
                "constraints": constraints,
            },
            "schema": [
                {
                    "name": obj_name,
                    "physicalType": "table",
                    "description": f"Schema and DAMA-DMBOK quality rules for '{obj_name}'.",
                    "properties": properties,
                    "quality": quality_checks,
                }
            ],
        }
        return contract

    @classmethod
    def generate_odcs_yaml(
        cls,
        df: pd.DataFrame,
        contract_name: str = "dataset_contract",
        table_name: str | None = None,
        scorecard: QualityScorecard | None = None,
        pii_report: PIIScanResult | None = None,
    ) -> str:
        """Serializes the generated ODCS v3.2.0 contract into clean YAML."""
        contract = cls.generate_odcs_dict(
            df,
            contract_name=contract_name,
            table_name=table_name,
            scorecard=scorecard,
            pii_report=pii_report,
        )
        return yaml.safe_dump(contract, sort_keys=False, allow_unicode=True, width=110)
