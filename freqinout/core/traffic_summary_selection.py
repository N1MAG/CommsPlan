"""Version dispatch for immutable source-linked reporting policies."""
from freqinout.core.traffic_summary_selection_v1 import FactUnit,FactLedger,selection_accounting,filter_fact_ledger
SELECTION_POLICY_VERSION=2

def build_fact_ledger(snapshot,**kwargs):
    if snapshot.schema_version>=5:
        from freqinout.core.traffic_summary_selection_v2 import build_fact_ledger as build
    else:
        from freqinout.core.traffic_summary_selection_v1 import build_fact_ledger as build
    return build(snapshot,**kwargs)

def fact_ledger_from_dict(data):
    if data.get('policy_version')==2:
        from freqinout.core.traffic_summary_selection_v2 import fact_ledger_from_dict as read
    else:
        from freqinout.core.traffic_summary_selection_v1 import fact_ledger_from_dict as read
    return read(data)
