import sys
import pandas as pd
import types

# Mock logger module
mock_logger = types.ModuleType('logger')
class Logger:
    def setLogger(self, prefix=''):
        import logging
        logging.basicConfig(level=logging.WARNING)
        return logging.getLogger(prefix)
mock_logger.Logger = Logger
sys.modules['logger'] = mock_logger

# Mock slack_sdk
mock_slack = types.ModuleType('slack_sdk')
mock_slack_errors = types.ModuleType('slack_sdk.errors')
class WebClient:
    def __init__(self, token=None): pass
class SlackApiError(Exception): pass
mock_slack.WebClient = WebClient
mock_slack_errors.SlackApiError = SlackApiError
sys.modules['slack_sdk'] = mock_slack
sys.modules['slack_sdk.errors'] = mock_slack_errors

from snowflake_mismatch_synchronizer import SnowflakeMismatchSynchronizer

# ---------------------------------------------------------------
# Mock connections — no real DB needed
# ---------------------------------------------------------------
class MockPGConn:
    app_key_values = {}
    logger = None
    def queryToDf(self, sql, logger=None):
        return pd.DataFrame()

class MockSFConn:
    def queryToDf(self, sql):
        return pd.DataFrame()

sync = SnowflakeMismatchSynchronizer(MockPGConn(), MockSFConn())

# ---------------------------------------------------------------
# Test 1 — Mismatches expected
# ---------------------------------------------------------------
print("--- Test 1: Mismatches expected ---")

pg_data = pd.DataFrame([
    {"ad_item_id": 51979, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 10000, "total_clicks": 500, "total_budget_spent": 1200.0},
    {"ad_item_id": 56224, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 5000,  "total_clicks": 200, "total_budget_spent": 800.0},
])

sf_data = pd.DataFrame([
    {"ad_item_id": 51979, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 9400,  "total_clicks": 375,  "total_budget_spent": 1200.0},
    {"ad_item_id": 56224, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 4980,  "total_clicks": 198,  "total_budget_spent": 798.0},
])

tol_index = {
    "total_impressions":  5.0,
    "total_clicks":       5.0,
    "total_budget_spent": 5.0,
}

results = sync._compare(
    pg_df=pg_data,
    sf_df=sf_data,
    group_cols=["ad_item_id", "ad_type", "hour_of_day", "date"],
    tol_index=tol_index,
    comparison_level="ad_item"
)

if results.empty:
    print("❌ No mismatches — FAIL")
else:
    print(f"🚨 {len(results)} mismatch(es) detected:\n")
    print(results.to_string(index=False))

# ---------------------------------------------------------------
# Test 2 — All within tolerance
# ---------------------------------------------------------------
print("\n--- Test 2: All within tolerance ---")

sf_ok = pd.DataFrame([
    {"ad_item_id": 51979, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 9980,  "total_clicks": 499,  "total_budget_spent": 1198.0},
    {"ad_item_id": 56224, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 4980,  "total_clicks": 198,  "total_budget_spent": 798.0},
])

results2 = sync._compare(
    pg_df=pg_data,
    sf_df=sf_ok,
    group_cols=["ad_item_id", "ad_type", "hour_of_day", "date"],
    tol_index=tol_index,
    comparison_level="ad_item"
)

if results2.empty:
    print("✅ No mismatches — as expected")
else:
    print(f"❌ Unexpected mismatches: {len(results2)}")

# ---------------------------------------------------------------
# Test 3 — SF way below PG
# ---------------------------------------------------------------
print("\n--- Test 3: SF way below PG ---")

sf_low = pd.DataFrame([
    {"ad_item_id": 51979, "ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 0, "total_clicks": 0, "total_budget_spent": 0.0},
])

results3 = sync._compare(
    pg_df=pg_data.head(1),
    sf_df=sf_low,
    group_cols=["ad_item_id", "ad_type", "hour_of_day", "date"],
    tol_index=tol_index,
    comparison_level="ad_item"
)

if results3.empty:
    print("❌ No mismatches — FAIL")
else:
    print(f"🚨 {len(results3)} mismatch(es):\n")
    print(results3.to_string(index=False))

# ---------------------------------------------------------------
# Test 4 — Ad type level
# ---------------------------------------------------------------
print("\n--- Test 4: Ad type level ---")

pg_type = pd.DataFrame([
    {"ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 50000, "total_clicks": 2000, "total_budget_spent": 5000.0},
])

sf_type = pd.DataFrame([
    {"ad_type": "PRODUCT", "hour_of_day": 10, "date": "2026-05-19",
     "total_impressions": 40000, "total_clicks": 2000, "total_budget_spent": 5000.0},
])

results4 = sync._compare(
    pg_df=pg_type,
    sf_df=sf_type,
    group_cols=["ad_type", "hour_of_day", "date"],
    tol_index=tol_index,
    comparison_level="ad_type"
)

if results4.empty:
    print("❌ No mismatches — FAIL")
else:
    print(f"🚨 {len(results4)} mismatch(es):\n")
    print(results4.to_string(index=False))