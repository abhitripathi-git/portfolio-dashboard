"""Ingestion package for 5paisa exports, CAMS/KFintech CAS, and manual trade deltas."""

from ingestion.cams_cas import import_cams_cas, parse_cams_cas
from ingestion.fivepaisa import import_fivepaisa_file, parse_fivepaisa_file
from ingestion.fivepaisa_suite import (
    apply_smart_upload_batch,
    parse_fivepaisa_folder,
    parse_fivepaisa_report_file,
    parse_smart_upload_batch,
)
from ingestion.manual_delta import add_manual_trades, parse_manual_trades

__all__ = [
    "parse_fivepaisa_file",
    "import_fivepaisa_file",
    "parse_fivepaisa_report_file",
    "parse_fivepaisa_folder",
    "parse_smart_upload_batch",
    "apply_smart_upload_batch",
    "parse_cams_cas",
    "import_cams_cas",
    "parse_manual_trades",
    "add_manual_trades",
]
