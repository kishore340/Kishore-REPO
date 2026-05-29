import pandas as pd
from logger import Logger
import time
import os
import io
import smtplib
from datetime import datetime
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText


class SnowflakeMismatchSynchronizer(Logger):
    """
    Detects mismatches in ad performance metrics between PostgreSQL and Snowflake.

    Compares these metrics per ad_item_id, ad_type, hour_of_day:
        - total_impressions
        - total_clicks
        - total_budget_spent

    Output format matches existing Slack alerts exactly:
        alert_type, identifier, partition, date, hour_of_day,
        observed_value, forecasted_value, alert_threshold,
        pct_deviation, direction

    Follows the same pattern as AnomaliesDetectionSynchronizer.
    """

    app_env = "PROD" if os.environ.get("DATA_OPS_APP_ENV") == "PPROD" else os.environ.get("DATA_OPS_APP_ENV") or "LOCAL"

    DEFAULT_TOLERANCE = 5.0
    SF_TABLE          = "AD_ITEM_PERFORMANCE_HOURLY"
    ALERT_TYPE        = "SF_PG_MISMATCH"

    # ------------------------------------------------------------------
    # PostgreSQL queries
    # ------------------------------------------------------------------

    _PG_AD_ITEM_QUERY = """
        SELECT
            ad_item_id,
            ad_type,
            hour_of_day,
            DATE(date_time AT TIME ZONE 'UTC')  AS date,
            SUM(total_impressions)              AS total_impressions,
            SUM(total_clicks)                   AS total_clicks,
            SUM(total_budget_spent)             AS total_budget_spent
        FROM ad_item_performance_hourly
        WHERE date_time >= CURRENT_TIMESTAMP - INTERVAL '2 hours'
          AND date_time <  CURRENT_TIMESTAMP - INTERVAL '1 hour'
        GROUP BY 1, 2, 3, 4
        ORDER BY 1, 2, 3;
    """

    _PG_AD_TYPE_QUERY = """
        SELECT
            ad_type,
            hour_of_day,
            DATE(date_time AT TIME ZONE 'UTC')  AS date,
            SUM(total_impressions)              AS total_impressions,
            SUM(total_clicks)                   AS total_clicks,
            SUM(total_budget_spent)             AS total_budget_spent
        FROM ad_item_performance_hourly
        WHERE date_time >= CURRENT_TIMESTAMP - INTERVAL '2 hours'
          AND date_time <  CURRENT_TIMESTAMP - INTERVAL '1 hour'
        GROUP BY 1, 2, 3
        ORDER BY 1, 2;
    """

    _TOLERANCE_QUERY = """
        SELECT
            metric_name    AS metric,
            value_1::float AS tolerance
        FROM analytics_keys_values
        WHERE metric_value = 'sf_mismatch_alert'
          AND metric_type  = 'tolerance';
    """

    # ------------------------------------------------------------------
    # Snowflake queries
    # ------------------------------------------------------------------

    _SF_AD_ITEM_QUERY = """
        SELECT
            AD_ITEM_ID                               AS ad_item_id,
            AD_TYPE                                  AS ad_type,
            HOUR_OF_DAY                              AS hour_of_day,
            DATE(CONVERT_TIMEZONE('UTC', DATE_TIME)) AS date,
            SUM(TOTAL_IMPRESSIONS)                   AS total_impressions,
            SUM(TOTAL_CLICKS)                        AS total_clicks,
            SUM(TOTAL_BUDGET_SPENT)                  AS total_budget_spent
        FROM {sf_table}
        WHERE DATE_TIME >= DATEADD('hour', -2, DATE_TRUNC('hour', CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP)))
          AND DATE_TIME <  DATEADD('hour', -1, DATE_TRUNC('hour', CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP)))
        GROUP BY 1, 2, 3, 4
        ORDER BY 1, 2, 3;
    """

    _SF_AD_TYPE_QUERY = """
        SELECT
            AD_TYPE                                  AS ad_type,
            HOUR_OF_DAY                              AS hour_of_day,
            DATE(CONVERT_TIMEZONE('UTC', DATE_TIME)) AS date,
            SUM(TOTAL_IMPRESSIONS)                   AS total_impressions,
            SUM(TOTAL_CLICKS)                        AS total_clicks,
            SUM(TOTAL_BUDGET_SPENT)                  AS total_budget_spent
        FROM {sf_table}
        WHERE DATE_TIME >= DATEADD('hour', -2, DATE_TRUNC('hour', CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP)))
          AND DATE_TIME <  DATEADD('hour', -1, DATE_TRUNC('hour', CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP)))
        GROUP BY 1, 2, 3
        ORDER BY 1, 2;
    """

    def __init__(self, pg_conn, sf_conn):
        self.pg_connection = pg_conn
        self.sf_connection = sf_conn
        self.logger        = self.setLogger()
        self.pg_connection.logger = self.logger
        self.slack_client  = self._initialize_slack_client()

    # ---------------------------------------------------------------------
    # Slack + Email
    # ---------------------------------------------------------------------

    def _initialize_slack_client(self):
        slack_token = os.getenv("SLACK_BOT_TOKEN")
        if slack_token:
            return WebClient(token=slack_token)
        self.logger.warning("Slack token not found. Notifications will not be sent.")
        return None

    def send_email_alert(self, subject, body, results_df=None):
        from_email = os.environ.get("ALERT_EMAIL_FROM") or os.environ.get("KPI_ALERT_EMAIL_FROM")
        password   = os.environ.get("ALERT_EMAIL_PASSWORD") or os.environ.get("KPI_ALERT_EMAIL_PASSWORD")
        to_emails  = os.environ.get("ALERT_EMAIL_TO") or os.environ.get("KPI_ALERT_EMAIL_TO")
        try:
            if results_df is not None and not results_df.empty:
                to_list    = to_emails.split(",") if "," in to_emails else [to_emails]
                html_table = results_df.to_html(index=False)
                msg = MIMEMultipart("alternative")
                msg["Subject"] = subject
                msg["From"]    = from_email
                msg["To"]      = ", ".join(to_list)
                msg.attach(MIMEText(body, "plain"))
                msg.attach(MIMEText(f"<html><body><p>{body}</p>{html_table}</body></html>", "html"))
                with smtplib.SMTP("smtp.gmail.com", 587) as server:
                    server.starttls()
                    server.login(from_email, password)
                    server.sendmail(from_email, to_list, msg.as_string())
            else:
                with smtplib.SMTP("smtp.gmail.com", 587) as server:
                    server.starttls()
                    server.login(from_email, password)
                    server.sendmail(from_email, to_emails, f"Subject: {subject}\n\n{body}")
            self.logger.info("Alert email sent successfully")
        except Exception as e:
            self.logger.error(f"Failed to send alert email: {str(e)}")

    def send_slack_notification(self, results_df, message_prefix):
        if not self.slack_client:
            self.logger.warning("Slack client not initialized. Notification not sent.")
            return
        slack_channel_id = os.getenv("SLACK_CHANNEL_ID")
        if not slack_channel_id:
            self.logger.warning("Slack channel ID not set. Notification not sent.")
            return
        try:
            csv_buffer = io.StringIO()
            results_df.to_csv(csv_buffer, index=False, na_rep='None')
            csv_buffer.seek(0)
            response = self.slack_client.files_upload_v2(
                channel=slack_channel_id,
                file=csv_buffer,
                filename="anomaly_results.csv",
                initial_comment=f"{message_prefix}"
            )
            if response["ok"]:
                self.logger.info("Mismatch file sent to Slack successfully")
            else:
                self.logger.error(f"Failed to send to Slack: {response}")
        except SlackApiError as e:
            self.logger.error(f"Slack API error: {e}")
        except Exception as e:
            self.logger.error(f"Unexpected Slack error: {e}")

    # ------------------------------------------------------------------
    # Data fetching
    # ------------------------------------------------------------------

    def _fetch_pg(self, sql_str, operation_name):
        start = time.time()
        self.logger.info(f"Started fetching {operation_name} from PostgreSQL")
        try:
            data = self.pg_connection.queryToDf(sql_str, logger=self.logger)
            self.logger.info(f"Finished {operation_name} || Rows: {len(data)} || Time: {round(time.time()-start,4)}sec")
            return data
        except Exception as e:
            self.logger.error(f"Failed {operation_name} from PG: {e}")
            raise e

    def _fetch_sf(self, sql_str, operation_name):
        start = time.time()
        self.logger.info(f"Started fetching {operation_name} from Snowflake")
        try:
            data = self.sf_connection.queryToDf(sql_str)
            data.columns = [col.lower() for col in data.columns]
            self.logger.info(f"Finished {operation_name} || Rows: {len(data)} || Time: {round(time.time()-start,4)}sec")
            return data
        except Exception as e:
            self.logger.error(f"Failed {operation_name} from Snowflake: {e}")
            raise e

    def _fetch_tolerances(self):
        try:
            tol_df    = self._fetch_pg(self._TOLERANCE_QUERY, "sf mismatch tolerances")
            tol_index = {}
            if not tol_df.empty:
                for _, row in tol_df.iterrows():
                    tol_index[str(row["metric"])] = float(row["tolerance"])
            return tol_index
        except Exception as e:
            self.logger.warning(f"Could not fetch tolerances — using default {self.DEFAULT_TOLERANCE}%: {e}")
            return {}

    def _get_tolerance(self, metric, tol_index):
        return tol_index.get(metric, self.DEFAULT_TOLERANCE)

    # ------------------------------------------------------------------
    # Core comparison — output matches existing Slack alert format exactly
    # ------------------------------------------------------------------

    def _compare(self, pg_df, sf_df, group_cols, tol_index, comparison_level):
        """
        Compares PG vs Snowflake per metric.

        Output columns match existing Slack alert CSV exactly:
            alert_type, identifier, partition, date, hour_of_day,
            observed_value, forecasted_value, alert_threshold,
            pct_deviation, direction
        """
        metrics   = ['total_impressions', 'total_clicks', 'total_budget_spent']
        merged    = pg_df.merge(sf_df, on=group_cols, how='outer', suffixes=('_pg', '_sf'))
        mismatches = []

        for _, row in merged.iterrows():

            # identifier — matches existing alerts (ad_item_id or ad_type)
            identifier = row.get('ad_item_id') if 'ad_item_id' in group_cols else row.get('ad_type')
            ad_type    = row.get('ad_type', 'UNKNOWN')
            date       = row.get('date_pg') or row.get('date_sf') or datetime.utcnow().date()
            hour       = row.get('hour_of_day', 'NA')

            for metric in metrics:
                pg_val   = float(row.get(f'{metric}_pg') or 0)
                sf_val   = float(row.get(f'{metric}_sf') or 0)
                tolerance = self._get_tolerance(metric, tol_index)

                # pct_deviation: negative = SF below PG, positive = SF above PG
                # matches existing alert format exactly
                if pg_val == 0:
                    pct_deviation = -100.0 if sf_val == 0 else 100.0
                else:
                    pct_deviation = ((sf_val - pg_val) / pg_val) * 100.0

                if abs(pct_deviation) > tolerance:
                    direction = "below threshold" if pct_deviation < 0 else "above threshold"
                    partition = str([ad_type, metric, comparison_level])

                    mismatches.append({
                        "alert_type":       self.ALERT_TYPE,
                        "identifier":       identifier,
                        "partition":        partition,
                        "date":             date,
                        "hour_of_day":      hour,
                        "observed_value":   round(sf_val, 4),   # SF = observed
                        "forecasted_value": round(pg_val, 4),   # PG = expected (source of truth)
                        "alert_threshold":  tolerance,
                        "pct_deviation":    round(pct_deviation, 2),
                        "direction":        direction,
                    })

                    self.logger.error(
                        f"MISMATCH [{metric}] id={identifier} | "
                        f"PG={pg_val} SF={sf_val} | "
                        f"deviation={round(pct_deviation,2)}% | {direction}"
                    )

        if not mismatches:
            return pd.DataFrame()

        return pd.DataFrame(mismatches).sort_values(
            "pct_deviation", ascending=True
        ).reset_index(drop=True)

    # ------------------------------------------------------------------
    # Main entry point — mirrors checkMetricsAnomalies()
    # ------------------------------------------------------------------

    def checkSnowflakeMismatches(self):
        """
        Main method — mirrors AnomaliesDetectionSynchronizer.checkMetricsAnomalies()

        Flow:
            1. Fetch ad item data from PG + Snowflake → compare
            2. Fetch ad type data from PG + Snowflake → compare
            3. Combine results
            4. Send Email + Slack if mismatches found
        """
        self.logger = self.setLogger(prefix='checkSnowflakeMismatches')
        start = time.time()
        self.logger.info("Started PG vs Snowflake mismatch detection")

        try:
            all_mismatches = pd.DataFrame()
            tol_index      = self._fetch_tolerances()

            # 1. Ad item comparison
            self.logger.info("Comparing ad item metrics: PG vs Snowflake")
            try:
                pg_ad_item = self._fetch_pg(self._PG_AD_ITEM_QUERY, "PG ad_item")
                sf_ad_item = self._fetch_sf(self._SF_AD_ITEM_QUERY.format(sf_table=self.SF_TABLE), "SF ad_item")
                if not pg_ad_item.empty and not sf_ad_item.empty:
                    result = self._compare(pg_ad_item, sf_ad_item,
                                           ['ad_item_id', 'ad_type', 'hour_of_day', 'date'],
                                           tol_index, 'ad_item')
                    if not result.empty:
                        all_mismatches = pd.concat([all_mismatches, result], ignore_index=True)
                        self.logger.warning(f"{len(result)} ad item mismatches found")
                    else:
                        self.logger.info("Ad item comparison — no mismatches ✅")
                else:
                    self.logger.warning("Skipping ad item — empty data from PG or Snowflake")
            except Exception as e:
                self.logger.error(f"Ad item comparison failed: {e}")

            # 2. Ad type comparison
            self.logger.info("Comparing ad type metrics: PG vs Snowflake")
            try:
                pg_ad_type = self._fetch_pg(self._PG_AD_TYPE_QUERY, "PG ad_type")
                sf_ad_type = self._fetch_sf(self._SF_AD_TYPE_QUERY.format(sf_table=self.SF_TABLE), "SF ad_type")
                if not pg_ad_type.empty and not sf_ad_type.empty:
                    result = self._compare(pg_ad_type, sf_ad_type,
                                           ['ad_type', 'hour_of_day', 'date'],
                                           tol_index, 'ad_type')
                    if not result.empty:
                        all_mismatches = pd.concat([all_mismatches, result], ignore_index=True)
                        self.logger.warning(f"{len(result)} ad type mismatches found")
                    else:
                        self.logger.info("Ad type comparison — no mismatches ✅")
                else:
                    self.logger.warning("Skipping ad type — empty data from PG or Snowflake")
            except Exception as e:
                self.logger.error(f"Ad type comparison failed: {e}")

            # 3. Alert
            if all_mismatches.empty:
                self.logger.info("PG vs Snowflake mismatch detection complete — no mismatches ✅")
            else:
                self.logger.warning(f"PG vs Snowflake — {len(all_mismatches)} mismatches found 🚨")
                message = (
                    f"{self.app_env}: PG vs Snowflake mismatch detected "
                    f"({len(all_mismatches)} metric(s) exceeded tolerance) 🚨"
                )
                self.send_email_alert(
                    subject="PG vs Snowflake Mismatch Alert",
                    body=message,
                    results_df=all_mismatches,
                )
                self.send_slack_notification(
                    results_df=all_mismatches,
                    message_prefix=message,
                )

            self.logger.info(f"Finished || Time: {round(time.time()-start,4)}sec")
            return all_mismatches

        except Exception as e:
            self.logger.error(f"Failed || Time: {round(time.time()-start,4)}sec || Error: {e}")
            raise e
