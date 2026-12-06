#!/usr/bin/env python3
from __future__ import annotations

import subprocess
import sys
import json
import os
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formatdate
from html import escape
from pathlib import Path

# Add scripts dir to path
SCRIPTS_DIR = Path(__file__).resolve().parent
PACKAGE_ROOT = SCRIPTS_DIR.parents[1]
if str(PACKAGE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT.parent))

from orchestrator import email_alerts
from orchestrator.project_config import PROJECT_CONFIG

ROOT = PROJECT_CONFIG.root
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))

try:
    from common import read_json
except ImportError:
    # Fallback if common.py can't be imported
    def read_json(path: Path) -> dict:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

def desktop_notifications_off() -> bool:
    settings_path = PROJECT_CONFIG.config_dir / "settings.json"
    try:
        return read_json(settings_path).get("desktop_notifications", True) is False
    except Exception:
        return False


def notify(title: str, message: str, job_id: str | None = None, summary: str | None = None) -> bool:
    if os.environ.get("ORCHESTRATOR_DISABLE_NOTIFICATIONS") == "1":
        print(f"      - Notifications disabled for: {title}")
        return False

    print(f"      - Sending notifications for: {title}")
    
    # 1. Desktop Notification (macOS), unless turned off under Configuration > Alerts
    try:
        if desktop_notifications_off():
            raise RuntimeError("turned off in Configuration > Alerts")
        safe_title = title.replace('"', '\\"')
        safe_message = message.replace('"', '\\"')
        subprocess.run(
            [
                "osascript",
                "-e",
                f'display notification "{safe_message}" with title "{safe_title}"'
            ],
            check=False,
            timeout=5 # Don't hang the whole script if osascript stalls
        )
    except Exception as e:
        print(f"      - Desktop notification skipped: {e}")

    # 2. Email Notification
    success = send_email_notification(title, message, job_id, summary)
    return success

def send_email_notification(title: str, message: str, job_id: str | None = None, summary: str | None = None,
                            *, root: Path | None = None, settings: dict | None = None, test: bool = False) -> bool:
    if settings is None:
        try:
            settings = read_json(PROJECT_CONFIG.config_dir / "settings.json")
        except (OSError, ValueError):
            return False
    emails = settings.get("notification_emails", [])
    if not emails and not test:
        return False

    # Determine status color
    header_color = "#22d3ee" # Cyan for info/unknown
    if "SUCCESS" in title.upper():
        header_color = "#22c55e" # Green
    elif "FAILED" in title.upper() or "FAILURE" in title.upper() or "ERROR" in title.upper():
        header_color = "#ef4444" # Red
    elif "PAUSED" in title.upper() or "CLARIFICATION" in title.upper():
        header_color = "#f59e0b" # Orange

    subject = f"[AI-WORKFLOW] {title}"
    if job_id:
        subject += f" ({job_id})"

    # Format the message (handling newlines for HTML)
    html_message = escape(message).replace("\n", "<br>")

    summary_section = ""
    if summary:
        html_summary = escape(summary).replace("\n", "<br>")
        summary_section = f"""
                <div class="section">
                    <div class="section-title">Accomplishment</div>
                    <div class="metadata" style="border-left-color: #22c55e;">
                        <div class="message" style="font-size: 14px; font-style: italic;">{html_summary}</div>
                    </div>
                </div>
        """

    # Modern HTML Template
    html_body = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #334155; margin: 0; padding: 0; }}
            .container {{ max-width: 600px; margin: 20px auto; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden; }}
            .header {{ background-color: {header_color}; color: white; padding: 20px; text-align: center; }}
            .header h1 {{ margin: 0; font-size: 20px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; }}
            .content {{ padding: 30px; background-color: #ffffff; }}
            .section {{ margin-bottom: 25px; }}
            .section-title {{ font-size: 12px; font-weight: 700; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 8px; }}
            .message {{ font-size: 16px; color: #1e293b; }}
            .metadata {{ background-color: #f8fafc; border-radius: 6px; padding: 15px; border-left: 4px solid #cbd5e1; }}
            .metadata-item {{ font-size: 13px; margin-bottom: 5px; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }}
            .metadata-label {{ font-weight: 600; color: #64748b; min-width: 80px; display: inline-block; }}
            .footer {{ padding: 15px; text-align: center; font-size: 12px; color: #94a3b8; background-color: #f8fafc; border-top: 1px solid #e2e8f0; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>{escape(title)}</h1>
            </div>
            <div class="content">
                {summary_section}
                <div class="section">
                    <div class="section-title">Message</div>
                    <div class="message">{html_message}</div>
                </div>

                <div class="section">
                    <div class="section-title">Job Details</div>
                    <div class="metadata">
                        <div class="metadata-item"><span class="metadata-label">ID:</span> {escape(job_id or 'N/A')}</div>
                        <div class="metadata-item"><span class="metadata-label">Project:</span> {escape(PROJECT_CONFIG.project_name)}</div>
                        <div class="metadata-item"><span class="metadata-label">Root:</span> {escape(str(ROOT))}</div>
                    </div>
                </div>
            </div>
            <div class="footer">
                Automated notification from Orchestrator
            </div>
        </div>
    </body>
    </html>
    """

    # Plain text fallback
    plain_body = f"{title}\n\n"
    if summary:
        plain_body += f"Accomplishment:\n{summary}\n\n"
    plain_body += f"{message}\n\n"
    if job_id:
        plain_body += f"Job ID: {job_id}\n"
    plain_body += f"Project: {PROJECT_CONFIG.project_name}\nRoot: {ROOT}\n"
    if test:
        plain_body, html_body = message, ""

    messages = []
    for recipient in emails:
        msg = MIMEMultipart("alternative")
        msg["From"] = "Orchestrator"
        msg["To"] = recipient
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg.attach(MIMEText(plain_body, "plain"))
        if html_body:
            msg.attach(MIMEText(html_body, "html"))
        messages.append(msg)

    try:
        email_alerts.deliver(root or ROOT, settings, messages, test=test)
    except email_alerts.EmailError as exc:
        if test:
            raise
        print(f"      - Email notification failed: {exc}")
        return False
    return True


def main() -> None:
    title = sys.argv[1] if len(sys.argv) > 1 else "AI workflow"
    message = sys.argv[2] if len(sys.argv) > 2 else "Notification"
    job_id = sys.argv[3] if len(sys.argv) > 3 else None
    summary = sys.argv[4] if len(sys.argv) > 4 else None
    success = notify(title, message, job_id, summary)
    if not success:
        sys.exit(1)

if __name__ == "__main__":
    main()
