#!/usr/bin/env python3
"""De-icing launch spend check (one-shot, Thursday 2026-12-17 morning).

Rule agreed 2026-12-04: after the first days live, if either platform's
de-icing campaign has spent more than $30 with no ice in the 4-day forecast,
recommend pausing it until a freeze is forecast.

Read-only. Pulls spend from Google Ads and Microsoft Ads plus the NWS forecast,
then emails the result. Changes nothing in either ad account.

Dual-credential: env secrets in CI, ~/.config/<service>/config.json locally.
  --dry-run   build and print the email, send nothing
"""
import csv
import json
import os
import smtplib
import sys
import tempfile
import urllib.request
from datetime import date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

START = date(2026, 12, 14)
LIMIT = 30.0
GOOGLE_CAMPAIGN_ID = "24590395340"
BING_CAMPAIGN_ID = "525327708"
TO_EMAILS = ["evelin@blackhilltx.com", "umair@blackhilltx.com"]
ZONES = "TXC439,TXC367,TXC251"          # Tarrant, Parker, Johnson
FORECAST_POINT = "32.7555,-97.3308"     # Fort Worth
DRY = "--dry-run" in sys.argv
TODAY = date.today()


def google():
    from google.ads.googleads.client import GoogleAdsClient
    if os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"):
        cfg = {k.lower().replace("google_ads_", ""): os.environ[k] for k in (
            "GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID", "GOOGLE_ADS_CLIENT_SECRET",
            "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_LOGIN_CUSTOMER_ID", "GOOGLE_ADS_CUSTOMER_ID")}
    else:
        with open(os.path.expanduser("~/.config/google-ads/config.json")) as f:
            cfg = json.load(f)
        cfg.setdefault("customer_id", "9637062915")
    client = GoogleAdsClient.load_from_dict(
        {k: cfg[k] for k in ("developer_token", "client_id", "client_secret",
                             "refresh_token", "login_customer_id")}
        | {"use_proto_plus": True, "timeout": 90})
    svc = client.get_service("GoogleAdsService")
    q = f"""SELECT campaign.status, metrics.cost_micros, metrics.clicks,
                   metrics.impressions, metrics.conversions
            FROM campaign WHERE campaign.id = {GOOGLE_CAMPAIGN_ID}
              AND segments.date BETWEEN '{START}' AND '{TODAY}'"""
    status, cost, clicks, imps, conv = "PAUSED (no days with data)", 0.0, 0, 0, 0.0
    for r in svc.search(customer_id=str(cfg["customer_id"]).replace("-", ""), query=q):
        status = r.campaign.status.name
        cost += r.metrics.cost_micros / 1e6
        clicks += r.metrics.clicks
        imps += r.metrics.impressions
        conv += r.metrics.conversions
    if status.startswith("PAUSED (no"):
        st = svc.search(customer_id=str(cfg["customer_id"]).replace("-", ""),
                        query=f"SELECT campaign.status FROM campaign WHERE campaign.id = {GOOGLE_CAMPAIGN_ID}")
        for r in st:
            status = r.campaign.status.name
    return status, cost, clicks, imps, conv


def bing():
    import bing_auth
    from bingads.service_client import ServiceClient
    from bingads.v13.reporting import ReportingDownloadParameters, ReportingServiceManager
    ad = bing_auth.get_authorization_data()
    account_id = int(os.environ.get("BING_ADS_ACCOUNT_ID") or 187239855)
    cm = ServiceClient("CampaignManagementService", version=13,
                       authorization_data=ad, environment="production")
    status = cm.GetCampaignsByIds(AccountId=account_id,
                                  CampaignIds={"long": [int(BING_CAMPAIGN_ID)]},
                                  CampaignType="Search").Campaigns.Campaign[0].Status
    rs = ServiceClient("ReportingService", version=13, authorization_data=ad, environment="production")
    req = rs.factory.create("CampaignPerformanceReportRequest")
    req.Aggregation = "Summary"
    req.Format = "Csv"
    req.ReturnOnlyCompleteData = False
    req.ExcludeReportHeader = True
    req.ExcludeReportFooter = True
    scope = rs.factory.create("AccountThroughCampaignReportScope")
    scope.AccountIds = {"long": [account_id]}
    scope.Campaigns = None
    req.Scope = scope
    t = rs.factory.create("ReportTime")
    t.PredefinedTime = None
    t.ReportTimeZone = "CentralTimeUSCanada"

    def d(x):
        o = rs.factory.create("Date")
        o.Day, o.Month, o.Year = x.day, x.month, x.year
        return o
    t.CustomDateRangeStart, t.CustomDateRangeEnd = d(START), d(TODAY)
    req.Time = t
    cols = rs.factory.create("ArrayOfCampaignPerformanceReportColumn")
    cols.CampaignPerformanceReportColumn.extend(
        ["CampaignId", "Impressions", "Clicks", "Spend", "Conversions"])
    req.Columns = cols
    rm = ReportingServiceManager(authorization_data=ad, poll_interval_in_milliseconds=5000,
                                 environment="production")
    f = rm.download_file(ReportingDownloadParameters(
        report_request=req, result_file_directory=tempfile.mkdtemp(), result_file_name="r.csv",
        overwrite_result_file=True, timeout_in_milliseconds=180000))
    cost, clicks, imps, conv = 0.0, 0, 0, 0.0
    if f:
        with open(f, encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                if row.get("CampaignId") == BING_CAMPAIGN_ID:
                    cost += float(row["Spend"] or 0)
                    clicks += int(row["Clicks"] or 0)
                    imps += int(row["Impressions"] or 0)
                    conv += float(row["Conversions"] or 0)
    return status, cost, clicks, imps, conv


def forecast():
    """Ice hits in active alerts or the next 4 days of the Fort Worth forecast."""
    ua = {"User-Agent": "BlackHill-DeIcing-SpendCheck/1.0", "Accept": "application/geo+json"}

    def get(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers=ua), timeout=30) as r:
            return json.load(r)
    hits = []
    for a in get(f"https://api.weather.gov/alerts/active?zone={ZONES}")["features"]:
        ev = a["properties"].get("event", "")
        if any(w in ev for w in ("Ice", "Freezing Rain", "Winter")):
            hits.append("NWS alert: " + ev)
    url = get(f"https://api.weather.gov/points/{FORECAST_POINT}")["properties"]["forecast"]
    summary = []
    for p in get(url)["properties"]["periods"][:8]:
        txt = p["shortForecast"].lower()
        summary.append(f"{p['name']}: {p['temperature']}°F, {p['shortForecast']}")
        icy = any(w in txt for w in ("freezing", "sleet", "ice", "wintry", "snow"))
        wet_cold = p["temperature"] <= 32 and any(w in txt for w in ("rain", "showers", "drizzle"))
        if icy or wet_cold:
            hits.append(f"{p['name']}: {p['shortForecast']} at {p['temperature']}°F")
    return hits, summary


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send(subject, html, plain):
    user = os.environ.get("GMAIL_EMAIL")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not pw:
        with open(os.path.expanduser("~/.config/gmail-sender/config.json")) as f:
            c = json.load(f)
        user, pw = c["email"], c["app_password"]
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = formataddr(("Black Hill Ads Monitor", user))
    msg["To"] = ", ".join(TO_EMAILS)
    msg.attach(MIMEText(plain, "plain"))
    msg.attach(MIMEText(html, "html"))
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls()
        s.login(user, pw)
        s.sendmail(user, TO_EMAILS, msg.as_string())


def main():
    results, errors = {}, []
    for name, fn in (("Google", google), ("Bing", bing)):
        try:
            results[name] = fn()
        except Exception as e:
            errors.append(f"{name}: {e}")
    try:
        hits, summary = forecast()
    except Exception as e:
        hits, summary = None, []
        errors.append(f"Forecast: {e}")

    rows, flags = [], []
    for name, (status, cost, clicks, imps, conv) in results.items():
        if cost > LIMIT and hits == []:
            call = "Pause until a freeze is forecast"
            flags.append(f"{name} ${cost:.2f}")
        elif cost > LIMIT:
            call = "Over $30, but ice is forecast: keep running"
        else:
            call = "Keep running"
        rows.append((name, str(status), f"${cost:.2f}", clicks, imps, f"{conv:g}", call))

    if flags:
        verdict = "Pause recommended: " + ", ".join(flags) + " spent with no ice in the forecast."
    elif errors:
        verdict = "Check incomplete. Some numbers could not be read (see below)."
    else:
        verdict = "Spend is fine. No action needed."
    if hits is None:
        wx = "The forecast could not be read."
    elif hits:
        wx = "Ice in the forecast: " + "; ".join(hits)
    else:
        wx = "No ice in the next 4 days."

    head = ("Platform", "Status", "Spend", "Clicks", "Impr.", "Conv.", "Call")
    plain = "\n".join([f"De-icing spend check, {TODAY}", "", verdict, "",
                       f"Spend since launch ({START} to {TODAY}). Rule: over ${LIMIT:.0f} "
                       "with no ice in the forecast = pause until a freeze is forecast.", ""]
                      + [" | ".join(map(str, r)) for r in [head] + rows]
                      + ["", wx, ""] + ["- " + s for s in summary]
                      + (["", "Not verified: " + "; ".join(errors)] if errors else []))
    td = 'style="padding:6px 10px;border-bottom:1px solid #DCD7C9;text-align:left"'
    table = "".join(f"<tr>{''.join(f'<td {td}>{esc(c)}</td>' for c in r)}</tr>" for r in rows)
    html = f"""<div style="font-family:Georgia,serif;color:#1A1A1A;max-width:640px">
<p style="font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:#A88433;margin:0 0 4px">Black Hill Landscaping</p>
<h1 style="font-size:22px;margin:0 0 10px">De-icing spend check</h1>
<p style="font-size:16px;margin:0 0 14px"><b>{esc(verdict)}</b></p>
<table style="border-collapse:collapse;width:100%;font-size:14px">
<tr>{''.join(f'<th {td}>{h}</th>' for h in head)}</tr>{table}</table>
<p style="margin:16px 0 6px"><b>{esc(wx)}</b></p>
<ul style="margin:0;padding-left:18px;font-size:13px">{''.join(f'<li>{esc(s)}</li>' for s in summary)}</ul>
{f'<p style="color:#8A2B2B">Not verified: {esc("; ".join(errors))}</p>' if errors else ''}
<p style="margin-top:18px;color:#5A5750;font-size:12px;border-top:1px solid #DCD7C9;padding-top:10px">
Spend since launch ({START} to {TODAY}). Rule agreed 4 Dec, campaigns live 14 Dec: over ${LIMIT:.0f} with no ice in the
forecast means pause until a freeze is forecast. This check changes nothing in either account.</p></div>"""

    print(plain)
    subject = f"De-icing spend check: {'pause recommended' if flags else ('incomplete' if errors else 'spend OK')}"
    if DRY:
        print("\nDRY RUN: no email sent.")
        return
    send(subject, html, plain)
    print(f"\nEmailed {', '.join(TO_EMAILS)}")


if __name__ == "__main__":
    main()
