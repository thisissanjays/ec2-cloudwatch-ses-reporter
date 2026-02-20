# EC2 Performance Reporting — Lambda Setup Guide

Bi-weekly CloudWatch metrics report (CPU + RAM) for tagged EC2 instances,
delivered via Amazon SES as a CSV email attachment.

---

## Prerequisites

- AWS CLI configured with admin access to the target account
- At least one EC2 instance tagged with a consistent key/value pair
- SES sender email verified in **us-west-2**
- (Optional) AWS CloudWatch Agent installed on EC2 instances for RAM metrics

---

## Step 1 — Create the IAM Execution Role

```bash
# Create the role with a Lambda trust policy
aws iam create-role \
  --role-name EC2ReportingLambdaRole \
  --assume-role-policy-document '{
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Principal": {"Service": "lambda.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }]
  }'

# Attach the custom policy from iam_policy.json
aws iam put-role-policy \
  --role-name EC2ReportingLambdaRole \
  --policy-name EC2ReportingPolicy \
  --policy-document file://iam_policy.json
```

---

## Step 2 — Package and Upload the Lambda Function

```bash
# Create a zip containing only the handler file
zip ec2_report.zip lambda_function.py

# Create the Lambda function (replace <ACCOUNT_ID> with your AWS account ID)
aws lambda create-function \
  --function-name EC2PerformanceReporter \
  --runtime python3.12 \
  --role arn:aws:iam::<ACCOUNT_ID>:role/EC2ReportingLambdaRole \
  --handler lambda_function.lambda_handler \
  --zip-file fileb://ec2_report.zip \
  --timeout 300 \
  --memory-size 256 \
  --region us-west-2
```

To update the code after changes:
```bash
zip ec2_report.zip lambda_function.py
aws lambda update-function-code \
  --function-name EC2PerformanceReporter \
  --zip-file fileb://ec2_report.zip \
  --region us-west-2
```

---

## Step 3 — Set Environment Variables

```bash
aws lambda update-function-configuration \
  --function-name EC2PerformanceReporter \
  --region us-west-2 \
  --environment "Variables={
    TAG_KEY=Environment,
    TAG_VALUE=Production,
    SENDER_EMAIL=reports@yourdomain.com,
    RECIPIENT_EMAILS=alice@example.com,bob@example.com,
    METRIC_PERIOD=3600
  }"
```

| Variable | Required | Description |
|---|---|---|
| `TAG_KEY` | Yes | EC2 tag key (e.g. `Environment`) |
| `TAG_VALUE` | Yes | EC2 tag value (e.g. `Production`) |
| `SENDER_EMAIL` | Yes | SES-verified sender address |
| `RECIPIENT_EMAILS` | Yes | Comma-separated recipient addresses |
| `METRIC_PERIOD` | No | Seconds per datapoint, default `3600` (1 hour) |

---

## Step 4 — Create the EventBridge Scheduled Trigger

```bash
# Create a rule that fires every 14 days
aws events put-rule \
  --name EC2ReportEvery14Days \
  --schedule-expression "rate(14 days)" \
  --state ENABLED \
  --region us-west-2

# Grant EventBridge permission to invoke the Lambda function
aws lambda add-permission \
  --function-name EC2PerformanceReporter \
  --statement-id EC2ReportSchedule \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn arn:aws:events:us-west-2:<ACCOUNT_ID>:rule/EC2ReportEvery14Days \
  --region us-west-2

# Attach the Lambda as the rule target (replace <ACCOUNT_ID> and <LAMBDA_ARN>)
aws events put-targets \
  --rule EC2ReportEvery14Days \
  --targets "Id=EC2ReportTarget,Arn=arn:aws:lambda:us-west-2:<ACCOUNT_ID>:function:EC2PerformanceReporter" \
  --region us-west-2
```

---

## Step 5 — Verify the SES Sender Email

In the AWS Console, go to **SES → Verified identities → Create identity** and verify your
sender email address. If your account is still in **SES sandbox mode**, recipient addresses
must also be individually verified.

To request production access (remove sandbox): SES Console → Account dashboard → Request production access.

---

## Step 6 — (Optional) Install CloudWatch Agent for RAM Metrics

RAM/Memory metrics require the CloudWatch Agent on each EC2 instance.

1. Install the agent on the instance:
   ```bash
   sudo yum install -y amazon-cloudwatch-agent  # Amazon Linux 2
   # or
   sudo apt-get install -y amazon-cloudwatch-agent  # Ubuntu
   ```

2. Create `/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json`:
   ```json
   {
     "metrics": {
       "namespace": "CWAgent",
       "metrics_collected": {
         "mem": {
           "measurement": ["mem_used_percent"],
           "metrics_collection_interval": 60
         }
       }
     }
   }
   ```

3. Start the agent:
   ```bash
   sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
     -a fetch-config -m ec2 \
     -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json -s
   ```

The EC2 instance's IAM role must also include `cloudwatch:PutMetricData` permission.

---

## Step 7 — Test with a Manual Invocation

```bash
aws lambda invoke \
  --function-name EC2PerformanceReporter \
  --payload '{}' \
  --region us-west-2 \
  response.json

cat response.json
```

Check CloudWatch Logs for execution details:
```
/aws/lambda/EC2PerformanceReporter
```

---

## CSV Report Format

```
Timestamp, InstanceID, InstanceName,
CPUUtilization_Avg, CPUUtilization_Min, CPUUtilization_Max,
MemoryUsedPercent_Avg, MemoryUsedPercent_Min, MemoryUsedPercent_Max
```

- **Timestamp**: ISO-8601 UTC (e.g. `2025-02-01T00:00:00+00:00`)
- **CPUUtilization**: Percentage (0–100), sourced from `AWS/EC2` namespace
- **MemoryUsedPercent**: Percentage (0–100), sourced from `CWAgent` namespace
- **N/A**: Appears in memory columns when CloudWatch Agent data is unavailable

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| No instances found | TAG_KEY / TAG_VALUE don't match instance tags (case-sensitive) |
| Memory columns all N/A | CloudWatch Agent not installed or not reporting `mem_used_percent` |
| Email not delivered | SES still in sandbox mode; verify recipient addresses |
| AccessDenied error | IAM role missing a required permission from `iam_policy.json` |
| Lambda timeout | Increase timeout or reduce number of instances/metric period |
