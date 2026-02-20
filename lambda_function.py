"""
EC2 Performance Reporting Lambda Function
=========================================
Fetches CPU and RAM metrics for tagged EC2 instances over the last 14 days
and emails a CSV report via Amazon SES.

Required environment variables:
  TAG_KEY          - EC2 tag key to filter target instances (e.g. "Environment")
  TAG_VALUE        - EC2 tag value to filter target instances (e.g. "Production")
  SENDER_EMAIL     - SES-verified sender email address
  RECIPIENT_EMAILS - Comma-separated list of recipient email addresses

Optional environment variables:
  METRIC_PERIOD    - CloudWatch metric granularity in seconds (default: 3600)
"""

import boto3
import csv
import io
import logging
import os
from datetime import datetime, timezone, timedelta
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "us-west-2")
REPORTING_DAYS = 14


# ---------------------------------------------------------------------------
# Instance discovery
# ---------------------------------------------------------------------------

def get_instances_by_tag(ec2_client, tag_key, tag_value):
    """
    Return a list of running EC2 instances matching the given tag key/value.

    Each entry is a dict: {'instance_id': str, 'instance_name': str}
    """
    instances = []
    paginator = ec2_client.get_paginator("describe_instances")
    pages = paginator.paginate(
        Filters=[
            {"Name": f"tag:{tag_key}", "Values": [tag_value]},
            {"Name": "instance-state-name", "Values": ["running"]},
        ]
    )
    for page in pages:
        for reservation in page["Reservations"]:
            for inst in reservation["Instances"]:
                instance_id = inst["InstanceId"]
                # Extract Name tag; fall back to instance ID if not set
                name = instance_id
                for tag in inst.get("Tags", []):
                    if tag["Key"] == "Name":
                        name = tag["Value"]
                        break
                instances.append({"instance_id": instance_id, "instance_name": name})

    logger.info(
        "Found %d instance(s) matching tag %s=%s", len(instances), tag_key, tag_value
    )
    return instances


# ---------------------------------------------------------------------------
# CloudWatch metric fetching
# ---------------------------------------------------------------------------

def get_metric_datapoints(
    cw_client, instance_id, namespace, metric_name, start_time, end_time, period
):
    """
    Fetch Average/Minimum/Maximum statistics for a single CloudWatch metric.

    Returns a dict keyed by UTC timestamp string:
      { "2025-02-01T00:00:00+00:00": {"avg": float, "min": float, "max": float}, ... }

    Returns an empty dict if no data is available (e.g. CloudWatch Agent not
    installed for RAM metrics).
    """
    response = cw_client.get_metric_statistics(
        Namespace=namespace,
        MetricName=metric_name,
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start_time,
        EndTime=end_time,
        Period=period,
        Statistics=["Average", "Minimum", "Maximum"],
    )

    datapoints = {}
    for dp in response.get("Datapoints", []):
        ts = dp["Timestamp"].astimezone(timezone.utc).isoformat()
        datapoints[ts] = {
            "avg": round(dp["Average"], 4),
            "min": round(dp["Minimum"], 4),
            "max": round(dp["Maximum"], 4),
        }

    logger.info(
        "Instance %s | %s/%s: %d datapoint(s) retrieved",
        instance_id,
        namespace,
        metric_name,
        len(datapoints),
    )
    return datapoints


# ---------------------------------------------------------------------------
# CSV builder
# ---------------------------------------------------------------------------

def build_csv(all_instance_data):
    """
    Merge CPU and RAM datapoints for all instances into a single CSV string.

    all_instance_data is a list of dicts:
      {
        'instance_id':   str,
        'instance_name': str,
        'cpu':           {ts: {'avg', 'min', 'max'}},
        'ram':           {ts: {'avg', 'min', 'max'}},  # may be empty
      }

    Rows are sorted by (instance_id, timestamp).
    Missing RAM values are represented as "N/A".
    """
    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Timestamp",
        "InstanceID",
        "InstanceName",
        "CPUUtilization_Avg",
        "CPUUtilization_Min",
        "CPUUtilization_Max",
        "MemoryUsedPercent_Avg",
        "MemoryUsedPercent_Min",
        "MemoryUsedPercent_Max",
    ])

    rows = []
    for entry in all_instance_data:
        instance_id = entry["instance_id"]
        instance_name = entry["instance_name"]
        cpu_data = entry["cpu"]
        ram_data = entry["ram"]

        # Union of all timestamps across CPU and RAM
        all_timestamps = sorted(set(list(cpu_data.keys()) + list(ram_data.keys())))

        for ts in all_timestamps:
            cpu = cpu_data.get(ts, {})
            ram = ram_data.get(ts, {})

            rows.append((
                ts,
                instance_id,
                instance_name,
                cpu.get("avg", "N/A"),
                cpu.get("min", "N/A"),
                cpu.get("max", "N/A"),
                ram.get("avg", "N/A"),
                ram.get("min", "N/A"),
                ram.get("max", "N/A"),
            ))

    # Sort by instance ID then timestamp
    rows.sort(key=lambda r: (r[1], r[0]))
    writer.writerows(rows)

    logger.info("CSV built: %d data rows across %d instance(s)", len(rows), len(all_instance_data))
    return output.getvalue()


# ---------------------------------------------------------------------------
# Email sender
# ---------------------------------------------------------------------------

def send_report_email(ses_client, sender, recipients, csv_data, start_date, end_date, instance_count):
    """
    Send the CSV report as an email attachment via Amazon SES.

    Uses send_raw_email so that the CSV can be included as a MIME attachment.
    """
    subject = f"EC2 Performance Report — {start_date} to {end_date}"
    filename = f"ec2_performance_report_{end_date}.csv"

    body_text = (
        f"EC2 Performance Report\n"
        f"======================\n"
        f"Reporting period : {start_date} to {end_date} ({REPORTING_DAYS} days)\n"
        f"Instances covered: {instance_count}\n"
        f"Metrics collected: CPU Utilization, Memory Used %\n\n"
        f"Please find the full report attached as a CSV file.\n\n"
        f"Note: Memory (RAM) metrics require the AWS CloudWatch Agent to be installed\n"
        f"and running on each EC2 instance. If MemoryUsedPercent columns show 'N/A',\n"
        f"the CloudWatch Agent is not reporting data for that instance.\n"
    )

    # Build multipart MIME message
    msg = MIMEMultipart()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)

    # Plain-text body
    msg.attach(MIMEText(body_text, "plain"))

    # CSV attachment
    attachment = MIMEBase("application", "octet-stream")
    attachment.set_payload(csv_data.encode("utf-8"))
    encoders.encode_base64(attachment)
    attachment.add_header("Content-Disposition", "attachment", filename=filename)
    msg.attach(attachment)

    response = ses_client.send_raw_email(
        Source=sender,
        Destinations=recipients,
        RawMessage={"Data": msg.as_string()},
    )

    message_id = response.get("MessageId", "unknown")
    logger.info("Email sent. SES MessageId: %s", message_id)
    return message_id


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def lambda_handler(event, context):
    """
    Main Lambda entry point.

    Reads environment variables, discovers tagged EC2 instances, fetches
    CloudWatch metrics for the last 14 days, builds a CSV, and emails it.
    """
    # --- Read and validate environment variables ---
    tag_key = os.environ.get("TAG_KEY", "").strip()
    tag_value = os.environ.get("TAG_VALUE", "").strip()
    sender_email = os.environ.get("SENDER_EMAIL", "").strip()
    recipient_emails_raw = os.environ.get("RECIPIENT_EMAILS", "").strip()

    missing = [
        name
        for name, val in [
            ("TAG_KEY", tag_key),
            ("TAG_VALUE", tag_value),
            ("SENDER_EMAIL", sender_email),
            ("RECIPIENT_EMAILS", recipient_emails_raw),
        ]
        if not val
    ]
    if missing:
        raise ValueError(f"Missing required environment variable(s): {', '.join(missing)}")

    recipients = [e.strip() for e in recipient_emails_raw.split(",") if e.strip()]
    if not recipients:
        raise ValueError("RECIPIENT_EMAILS must contain at least one valid email address.")

    metric_period = int(os.environ.get("METRIC_PERIOD", "3600"))

    # --- Time window: last 14 days ---
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=REPORTING_DAYS)
    start_date = start_time.strftime("%Y-%m-%d")
    end_date = end_time.strftime("%Y-%m-%d")

    logger.info(
        "Starting EC2 performance report | Period: %s to %s | Tag: %s=%s",
        start_date,
        end_date,
        tag_key,
        tag_value,
    )

    # --- AWS clients ---
    ec2_client = boto3.client("ec2", region_name=REGION)
    cw_client = boto3.client("cloudwatch", region_name=REGION)
    ses_client = boto3.client("ses", region_name=REGION)

    # --- Discover instances ---
    instances = get_instances_by_tag(ec2_client, tag_key, tag_value)

    if not instances:
        logger.warning(
            "No running instances found with tag %s=%s. No report will be sent.",
            tag_key,
            tag_value,
        )
        return {
            "statusCode": 200,
            "body": f"No instances found with tag {tag_key}={tag_value}. Email not sent.",
        }

    # --- Fetch metrics for each instance ---
    all_instance_data = []
    for inst in instances:
        instance_id = inst["instance_id"]
        logger.info("Fetching metrics for instance: %s (%s)", instance_id, inst["instance_name"])

        cpu_data = get_metric_datapoints(
            cw_client,
            instance_id,
            namespace="AWS/EC2",
            metric_name="CPUUtilization",
            start_time=start_time,
            end_time=end_time,
            period=metric_period,
        )

        ram_data = get_metric_datapoints(
            cw_client,
            instance_id,
            namespace="CWAgent",
            metric_name="mem_used_percent",
            start_time=start_time,
            end_time=end_time,
            period=metric_period,
        )

        all_instance_data.append({
            "instance_id": instance_id,
            "instance_name": inst["instance_name"],
            "cpu": cpu_data,
            "ram": ram_data,
        })

    # --- Build CSV ---
    csv_data = build_csv(all_instance_data)

    # --- Send email ---
    message_id = send_report_email(
        ses_client,
        sender=sender_email,
        recipients=recipients,
        csv_data=csv_data,
        start_date=start_date,
        end_date=end_date,
        instance_count=len(instances),
    )

    return {
        "statusCode": 200,
        "body": (
            f"Report sent successfully. "
            f"Instances: {len(instances)}, SES MessageId: {message_id}"
        ),
    }
