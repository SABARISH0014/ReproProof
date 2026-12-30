"""Report version 1, which was written until Day 27. It is only read, never written.

`result.verified` was also true for limited repairs. Read `repair_validation` there, and
never compare the value with that of version 2. `docs/reports/v1.schema.json` is frozen.
"""

import json
from typing import Any, Literal, Self

from pydantic import ConfigDict, model_validator

from reproproof import job_output
from reproproof.job_output import (
    ORACLE_FLAGS,
    REPAIR_VALIDATION,
    REPORT_STATES,
    UNVERIFIED_OUTCOMES,
    AiReportBase,
    ReportBase,
)


class AiReport(AiReportBase):
    """What the AI search used. It holds no text of a conversation."""


def _report_schema(schema: dict[str, Any]) -> None:
    schema["allOf"] = [
        {
            "if": {
                "properties": {"outcome": {"const": outcome}},
                "required": ["outcome"],
            },
            "then": {
                "properties": {
                    "state": {"const": state.value},
                    **(
                        {
                            "archive_sha256": {"type": "string"},
                            "result": {
                                "type": "object",
                                "properties": {"verified": {"const": True}},
                                "required": ["verified"],
                            },
                        }
                        if outcome == "repaired"
                        else {
                            "archive_sha256": {"type": "null"},
                            "repair_validation": {"type": "null"},
                            **(
                                {
                                    "result": {
                                        "properties": {"verified": {"const": False}}
                                    }
                                }
                                if outcome in UNVERIFIED_OUTCOMES
                                else {}
                            ),
                        }
                    ),
                },
                "required": ["archive_sha256", "result"]
                if outcome == "repaired"
                else [],
            },
        }
        for outcome, state in REPORT_STATES.items()
    ] + [
        {
            "if": {
                "properties": {"validation": {"const": validation}},
                "required": ["validation"],
            },
            "then": {
                "properties": {
                    "test_oracle_existed": {"enum": list(flags)},
                    "repair_validation": {
                        "enum": [
                            None,
                            *filter(None, [REPAIR_VALIDATION.get(validation)]),
                        ]
                    },
                }
            },
        }
        for validation, flags in ORACLE_FLAGS.items()
    ]


class JobReport(ReportBase):
    model_config = ConfigDict(json_schema_extra=_report_schema)

    report_version: Literal["1"] = "1"
    # These two are absent from reports written before Day 25. Empty for `analyse`.
    strategy: Literal["rule", "ai"] | None = None
    ai: AiReport | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        self.check_shared()
        if self.outcome == "repaired" and (
            self.result is None
            or not self.result.verified
            or self.archive_sha256 is None
        ):
            raise ValueError(
                "A repaired report requires verification and an archive checksum"
            )
        return self


def read_report(raw: bytes | str) -> JobReport | job_output.JobReport:
    """Read a report of any version. The type says what `verified` means in it."""
    document = json.loads(raw)
    version = document.get("report_version") if isinstance(document, dict) else None
    if version == "1":
        return JobReport.model_validate_json(raw)
    if version == "2":
        return job_output.JobReport.model_validate_json(raw)
    raise ValueError("Unknown report version")
