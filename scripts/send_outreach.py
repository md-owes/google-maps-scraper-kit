import argparse
import csv
import datetime
import html
import json
import os
import random
import re
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from email.utils import make_msgid

# Windows console UTF-8 fix
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Default SMTP port (465 for SSL, 587 for STARTTLS)
DEFAULT_SMTP_PORT = 465

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.+-]*[a-zA-Z0-9]@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,24}$")

try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import scrape as _scrape_validator
except Exception:
    _scrape_validator = None


def sanitize_emails(raw_email_str: str) -> list[str]:
    """Parse comma or semicolon separated emails, validate syntax, and drop junk/placeholder addresses."""
    if not raw_email_str:
        return []
    candidates = re.split(r"[,;\s]+", raw_email_str.strip())
    valid = []
    for cand in candidates:
        cand = cand.strip().lower()
        if not cand or ".." in cand or not EMAIL_REGEX.match(cand):
            continue
        if _scrape_validator is not None and not _scrape_validator.is_real_email(cand):
            continue
        if cand not in valid:
            valid.append(cand)
    return valid


def load_sent_log(log_path: str) -> set[str]:
    """Load set of recipient emails already successfully messaged."""
    if not os.path.exists(log_path):
        return set()
    try:
        with open(log_path, mode="r", encoding="utf-8") as f:
            data = json.load(f)
            return set(data.get("sent_emails", []))
    except (OSError, json.JSONDecodeError):
        return set()


def record_sent_email(log_path: str, email_addr: str, meta: dict):
    """Persist a sent email to log file."""
    data = {"sent_emails": [], "history": []}
    if os.path.exists(log_path):
        try:
            with open(log_path, mode="r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass

    sent_set = set(data.get("sent_emails", []))
    sent_set.add(email_addr.lower())
    data["sent_emails"] = sorted(list(sent_set))

    meta_record = {
        "email": email_addr,
        "timestamp": datetime.datetime.now().isoformat(),
        **meta
    }
    history = data.get("history", [])
    history.append(meta_record)
    data["history"] = history

    try:
        with open(log_path, mode="w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError as e:
        print(f"⚠️ Warning: Could not update sent log {log_path}: {e}")


def html_to_plain_text(html_content: str) -> str:
    """Extract readable fallback plain text from an HTML document."""
    # Remove script and style tags
    clean = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html_content, flags=re.DOTALL | re.IGNORECASE)
    # Convert breaks and paragraphs to newlines
    clean = re.sub(r"<(br|p|div|tr)[^>]*>", "\n", clean, flags=re.IGNORECASE)
    # Strip remaining HTML tags
    clean = re.sub(r"<[^>]+>", "", clean)
    clean = html.unescape(clean)
    # Collapse excess whitespace
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    return "\n\n".join(lines)


def render_template(template_str: str, row: dict) -> str:
    """Replace placeholders in template with business row values."""
    rendered = template_str
    # Standard mapping
    title = row.get("title", "").strip() or "there"
    category = row.get("category", "").strip() or "Business"
    city = row.get("city", "").strip() or "your area"

    # Replace common placeholder variations
    replacements = {
        "{{title}}": title,
        "{{business_name}}": title,
        "{{name}}": title,
        "{{category}}": category,
        "{{city}}": city,
    }
    for placeholder, val in replacements.items():
        rendered = rendered.replace(placeholder, val)

    return rendered


def main():
    parser = argparse.ArgumentParser(
        description="Send personalized HTML outreach emails to scraped leads via SMTP."
    )
    parser.add_argument("--csv", help="Path to input leads CSV file (e.g. leads_enriched.csv)")
    parser.add_argument("--to", help="Test recipient email address(es), comma-separated (bypasses CSV)")
    parser.add_argument("--template", required=True, help="Path to HTML email template file")
    parser.add_argument("--subject", default="Hello {{title}}",
                        help="Subject line (supports {{title}}, {{city}})")
    parser.add_argument("--sender-email", default=os.getenv("SMTP_EMAIL", ""),
                        help="Sender email address (or set SMTP_EMAIL env var)")
    parser.add_argument("--sender-name", default=os.getenv("SMTP_SENDER_NAME", "Outreach Team"),
                        help="Friendly sender display name (default: Outreach Team)")
    parser.add_argument("--smtp-host", default=os.getenv("SMTP_HOST", ""),
                        help="SMTP server hostname (or set SMTP_HOST env var)")
    parser.add_argument("--smtp-port", type=int, default=int(os.getenv("SMTP_PORT", DEFAULT_SMTP_PORT)),
                        help="SMTP server port (default: 465 SSL; uses STARTTLS on 587)")
    parser.add_argument("--limit", type=int, default=25,
                        help="Maximum emails to send in this session (recommended: 20-40)")
    parser.add_argument("--min-delay", type=int, default=30,
                        help="Minimum delay in seconds between emails (default: 30)")
    parser.add_argument("--max-delay", type=int, default=60,
                        help="Maximum delay in seconds between emails (default: 60)")
    parser.add_argument("--log", default="outreach_sent.json",
                        help="Path to JSON file tracking previously sent emails to avoid duplicates")
    parser.add_argument("--min-confidence", choices=("any", "medium", "high"), default="any",
                        help="Only email leads meeting this email_confidence level from enrich.py (default: any)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Simulate sending without connecting to SMTP server")

    args = parser.parse_args()

    if not args.to and not args.csv:
        sys.exit("✗ Either --to (for testing) or --csv (for leads) must be provided.")
    if args.csv and not os.path.exists(args.csv):
        sys.exit(f"✗ CSV file not found: {args.csv}")
    if not os.path.exists(args.template):
        sys.exit(f"✗ Template file not found: {args.template}")

    with open(args.template, "r", encoding="utf-8") as f:
        html_template = f.read()

    # Load previously sent addresses (ignored if --to is specified)
    sent_set = set() if args.to else load_sent_log(args.log)
    if not args.to:
        print(f"ℹ Loaded {len(sent_set)} previously sent email address(es) from {args.log}")

    queue = []
    if args.to:
        test_recipients = sanitize_emails(args.to)
        if not test_recipients:
            sys.exit(f"✗ No valid email address provided in --to: {args.to}")
        for test_email in test_recipients:
            dummy_row = {
                "title": "Sample Business",
                "category": "Local Business",
                "city": "Austin",
                "emails": test_email,
            }
            queue.append((test_email, dummy_row))
    else:
        # Load leads
        with open(args.csv, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            leads = list(reader)

        print(f"ℹ Loaded {len(leads)} total rows from {args.csv}")

        # Run business-affinity & cross-row poisoning scrubber as a safety net before queuing
        if _scrape_validator is not None:
            dropped_emails, _ = _scrape_validator.clean_rows_contacts(leads)
            if dropped_emails:
                print(f"ℹ Filtered out {dropped_emails} mismatched, placeholder, or cross-row poisoned email(s)")

        # Filter eligible leads and deduplicate recipients across the entire session
        allowed_conf = {"high"} if args.min_confidence == "high" else ({"high", "medium"} if args.min_confidence == "medium" else None)
        queued_emails = set(sent_set)
        for row in leads:
            if allowed_conf is not None:
                conf = (row.get("email_confidence") or "").strip().lower()
                if conf and conf not in allowed_conf:
                    continue
            valid_emails = sanitize_emails(row.get("emails", ""))
            for email in valid_emails:
                if email not in queued_emails:
                    queue.append((email, row))
                    queued_emails.add(email)
                    break  # Pick first valid unsent, unqueued email per business

    print(f"ℹ {len(queue)} lead(s) ready to contact (unemailed and with valid email address)")
    if not queue:
        print("✓ Nothing to send. All eligible leads have already been contacted.")
        return

    # Validate SMTP config & password if not dry-run
    if not args.dry_run:
        if not args.sender_email:
            sys.exit("✗ --sender-email (or SMTP_EMAIL env var) is required when not using --dry-run.")
        if not args.smtp_host:
            sys.exit("✗ --smtp-host (or SMTP_HOST env var) is required when not using --dry-run.")
    sender_email = args.sender_email or "sender@example.com"

    password = os.getenv("SMTP_PASSWORD")
    if not args.dry_run and not password:
        password = input(f"Enter SMTP password / app password for '{sender_email}': ").strip()
        if not password:
            sys.exit("✗ SMTP password is required to send emails. Aborting.")

    to_send = queue[:args.limit]
    print(f"\n▶ Starting campaign: sending up to {len(to_send)} email(s) in this session.")
    if args.dry_run:
        print("▶ [DRY RUN MODE] No real emails will be transmitted.\n")

    sent_count = 0
    ssl_context = ssl.create_default_context()

    server = None
    if not args.dry_run:
        try:
            print(f"Connecting to SMTP server ({args.smtp_host}:{args.smtp_port})...")
            if args.smtp_port == 587:
                server = smtplib.SMTP(args.smtp_host, args.smtp_port)
                server.starttls(context=ssl_context)
            else:
                server = smtplib.SMTP_SSL(args.smtp_host, args.smtp_port, context=ssl_context)
            server.login(sender_email, password)
            print("✓ SMTP authentication successful.\n")
        except Exception as e:
            sys.exit(f"✗ SMTP Connection/Login failed: {e}\n  (Check SMTP host/port and use an App Password if required)")

    try:
        for idx, (recipient, row) in enumerate(to_send, 1):
            biz_name = row.get("title", "").strip() or "Recipient"
            subject = render_template(args.subject, row)
            html_body = render_template(html_template, row)
            plain_body = html_to_plain_text(html_body)

            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = f"{args.sender_name} <{sender_email}>"
            msg["To"] = recipient
            msg["Reply-To"] = sender_email
            # Authentic Message-ID domain matching for Outlook/Exchange
            sender_domain = sender_email.split("@")[-1]
            msg["Message-ID"] = make_msgid(domain=sender_domain)

            # Fallback plain text part (crucial for spam filters)
            msg.set_content(plain_body)
            # HTML payload
            msg.add_alternative(html_body, subtype="html")

            print(f"[{idx}/{len(to_send)}] Sending to: {recipient} ({biz_name})")
            print(f"    Subject: {subject}")

            if not args.dry_run and server:
                try:
                    server.send_message(msg)
                    print(f"    ✓ Sent successfully.")
                    record_sent_email(args.log, recipient, {
                        "title": biz_name,
                        "subject": subject,
                        "csv_file": args.csv
                    })
                    sent_set.add(recipient)
                    sent_count += 1
                except Exception as e:
                    print(f"    ✗ Failed to deliver: {e}")
                    continue
            else:
                print("    ✓ [Simulated sent in dry-run]")
                sent_count += 1

            # Inter-email jitter delay to protect domain reputation and avoid spam flags
            if idx < len(to_send):
                delay = 0 if args.dry_run else random.randint(args.min_delay, args.max_delay)
                if not args.dry_run:
                    print(f"    ⏳ Pausing {delay}s to maintain high deliverability and avoid spam triggers...")
                    time.sleep(delay)

    except KeyboardInterrupt:
        print("\n\n⚠️ Sending paused by user. Sent state is recorded.")
    finally:
        if server:
            try:
                server.quit()
            except Exception:
                pass

    print(f"\n✓ Session complete. {sent_count} email(s) successfully delivered.")
    print(f"  Sent history updated in: {args.log}")


if __name__ == "__main__":
    main()