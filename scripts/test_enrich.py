"""Unit tests for scripts/enrich.py (standalone deep website enricher) and scrape.py --maps-only."""
import csv
import io
import os
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import enrich
import scrape


class DeepExtraction(unittest.TestCase):
    def test_extract_deep_emails_all_obfuscations_and_structured_data(self):
        cf_hex = "5a" + "".join(f"{b ^ 0x5a:02x}" for b in b"cf@greenwood.co.uk")
        html = f"""
        <html><head>
          <style>/* Lato font fontauthor@gmail.com team@latofonts.com */</style>
          <script>var re = /.+@gmail.coma/; var a = 'manager' + '@' + 'greenwood.co.uk';</script>
          <script>var b = ['sales', 'greenwood.co.uk'].join('@');</script>
          <script id="__NEXT_DATA__" type="application/json">{{"props":{{"officialEmail":"desk@greenwood.co.uk"}}}}</script>
          <script type="application/ld+json">{{"@type":"LocalBusiness","email":"info@greenwood.co.uk"}}</script>
        </head><body>
          <span data-email="contact@greenwood.co.uk">Mail</span>
          <span data-user="bookings" data-domain="greenwood.co.uk">Book</span>
          <span style="unicode-bidi:bidi-override;direction:rtl;">ku.oc.doowneerg@nimda</span>
          <span data-cfemail="{cf_hex}">[email protected]</span>
          <p>Write to office [at] greenwood [dot] co [dot] uk</p>
          <footer><p>Designed by <a href="mailto:dev@agency.test">Agency</a></p></footer>
        </body></html>
        """
        found = enrich.extract_deep_emails(html, "https://www.greenwood.co.uk")
        for expected in (
            "info@greenwood.co.uk",
            "desk@greenwood.co.uk",
            "manager@greenwood.co.uk",
            "sales@greenwood.co.uk",
            "contact@greenwood.co.uk",
            "bookings@greenwood.co.uk",
            "admin@greenwood.co.uk",
            "cf@greenwood.co.uk",
            "office@greenwood.co.uk",
        ):
            self.assertIn(expected, found)
        for forbidden in ("fontauthor@gmail.com", "team@latofonts.com", ".+@gmail.coma", "dev@agency.test"):
            self.assertNotIn(forbidden, found)

    def test_extract_emails_from_pdf_flate_and_uri(self):
        stream_text = b"BT /F1 12 Tf (Contact Email: )(sales)(@acmecafe.test) Tj ET"
        compressed = zlib.compress(stream_text)
        pdf = (
            b"%PDF-1.4\n"
            b"1 0 obj << /URI (mailto:hello@acmecafe.test) >> endobj\n"
            b"2 0 obj << /Filter /FlateDecode >>\nstream\n"
            + compressed
            + b"\nendstream\nendobj\n%%EOF"
        )
        found = enrich.extract_emails_from_pdf(pdf, "https://acmecafe.test")
        self.assertEqual(found, ["hello@acmecafe.test", "sales@acmecafe.test"])
        self.assertEqual(enrich.extract_emails_from_pdf(b"not a pdf", "https://acmecafe.test"), [])

    def test_extract_deep_phones_address_and_socials(self):
        html = """
        <script type="application/ld+json">{
          "@type": "LocalBusiness",
          "telephone": "+1-512-555-6789",
          "address": {
            "streetAddress": "42 Congress Ave",
            "addressLocality": "Austin",
            "addressRegion": "TX",
            "postalCode": "78701"
          },
          "sameAs": ["https://www.linkedin.com/company/greenwood-bakery"]
        }</script>
        <a href="https://wa.me/15125556655">WhatsApp</a>
        <a href="https://www.instagram.com/greenwood_bakery">IG</a>
        """
        self.assertEqual(enrich.extract_deep_phones(html), ("+15125556789", "+15125556655"))
        self.assertEqual(enrich.extract_deep_address(html), "42 Congress Ave, Austin, TX, 78701")
        socials = enrich.extract_deep_socials(html)
        self.assertEqual(socials["instagram"], "https://www.instagram.com/greenwood_bakery")
        self.assertEqual(socials["linkedin"], "https://www.linkedin.com/company/greenwood-bakery")

    def test_extract_labeled_phone_and_address_tag(self):
        html = "<p>Helpline: +1 512 412 9876</p><address>12 South Lamar Blvd, Austin TX 78704</address>"
        self.assertEqual(enrich.extract_deep_phones(html), ("+15124129876", ""))
        self.assertEqual(enrich.extract_deep_address(html), "12 South Lamar Blvd, Austin TX 78704")

    def test_large_builder_page_over_400kb_strips_huge_script_and_extracts_footer_email(self):
        # Simulates a >500 KB builder page with a large inline JSON script containing a plugin email
        # before the body, and the real business emails past byte 500,000 in the footer.
        huge_script = '<script type="application/json" id="wix-viewer-model">' + ('{"widget":"support@pluginvendor.test"},' * 15000) + '</script>'
        body = (
            "<body><p>" + "Riverdale Bistro welcomes guests daily in Austin. " * 10 + "</p>"
            '<footer><a href="mailto:office@riverdale.test">office@riverdale.test</a>'
            '<a href="mailto:careers@riverdale.test">careers@riverdale.test</a></footer></body>'
        )
        html = f"<html><head>{huge_script}</head>{body}</html>"
        self.assertGreater(len(html), 500_000)
        found = enrich.extract_deep_emails(html, "https://www.riverdale.test")
        self.assertEqual(found, ["office@riverdale.test", "careers@riverdale.test"])
        self.assertNotIn("support@pluginvendor.test", found)
        row = {"title": "Northstar Roasters", "website": "https://northstarroasters.test/", "category": "Glass & mirror shop", "phone": ""}
        page = "<html><body>" + "Northstar Roasters freshly roasted coffee beans delivered daily. " * 8 + "</body></html>"
        self.assertTrue(scrape.owns_site(page, row))

    def test_brand_script_and_spa_bundle_extraction_with_noise_rejection(self):
        # SSR JSON inline script (Next.js App Router / hydration payloads)
        ssr = (
            '<html><body><p>Apex Dental North</p>'
            '<script>self.__next_f.push([1,"write to info@apexgroup.test or support@pluginvendor.test"])</script>'
            '</body></html>'
        )
        row_n = {"title": "Apex Dental - North", "website": "https://branches.apexdental.test/north/home"}
        self.assertEqual(enrich.extract_brand_script_emails(ssr, row_n), ["info@apexgroup.test"])

        # Vite/React SPA shell + same-host JS bundle (rejects unrelated package author emails)
        spa_html = '<!doctype html><html><body><div id="root"></div><script src="/assets/index-abc.js"></script></body></html>'
        row_s = {"title": "Sunbeam Bakery", "website": "https://sunbeambakery.test/"}
        js_bundle = b'const author="pkgauthor@osslib.test"; const contact="sunbeambakery@gmail.com";'
        with mock.patch.object(enrich, "_fetch_bytes", return_value=js_bundle):
            self.assertEqual(enrich.extract_spa_bundle_emails(spa_html, "https://sunbeambakery.test/", row_s),
                             ["sunbeambakery@gmail.com"])

    def test_glued_label_prefix_and_junk_local_cleanup(self):
        self.assertEqual(scrape._normalize_email("Email-contactoffice@gmail.com"), "contactoffice@gmail.com")
        self.assertEqual(scrape._normalize_email("%20bookings2025@gmail.com"), "bookings2025@gmail.com")
        self.assertFalse(scrape.is_real_email("infoname@gmail.com"))
        r = {"title": "Oakridge Bistro", "website": "https://oakridge.test/"}
        self.assertEqual(scrape.filter_emails_for_row(["oakridgebistro@gmail.com", "infoname@gmail.com"], r),
                         ["oakridgebistro@gmail.com"])

    def test_allow_expired_ssl_opt_in_only_retries_cert_verify_errors(self):
        scrape._BLOCKED_HOSTS.clear()
        cert_err = scrape.ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED")
        # Default False: cert error blocks host and does NOT call insecure opener
        with mock.patch.object(scrape, "_is_public_host", return_value=True), \
             mock.patch.object(scrape, "_open_html", side_effect=cert_err) as op:
            self.assertEqual(scrape._fetch_html("https://expired-biz.test/"), "")
            self.assertEqual(op.call_count, 1)
            self.assertIn("expired-biz.test", scrape._BLOCKED_HOSTS)
        # Opt-in True: retries with _OPENER_INSECURE on cert verify error
        scrape._BLOCKED_HOSTS.clear()
        prev = scrape._ALLOW_EXPIRED_SSL
        scrape._ALLOW_EXPIRED_SSL = True
        try:
            with mock.patch.object(scrape, "_is_public_host", return_value=True), \
                 mock.patch.object(scrape, "_open_html", side_effect=[cert_err, "<p>info@expired-biz.test</p>"]) as op:
                self.assertIn("info@expired-biz.test", scrape._fetch_html("https://expired-biz.test/"))
                self.assertEqual(op.call_count, 2)
                self.assertIs(op.call_args_list[1][0][0], scrape._OPENER_INSECURE)
        finally:
            scrape._ALLOW_EXPIRED_SSL = prev
            scrape._BLOCKED_HOSTS.clear()


class PageDiscovery(unittest.TestCase):
    def test_discovers_business_pages_iframes_pdfs_and_sitemap(self):
        home = """
        <a href="/privacy-policy">Privacy</a>
        <a href="/about-us">About Us</a>
        <a href="/our-team">Our Team</a>
        <a href="/locations">Locations</a>
        <a href="/contact-us">Contact Us</a>
        <a href="/docs/Company-Brochure-2025.pdf">Download Brochure PDF</a>
        <a href="/gallery/photo.jpg">Photo</a>
        <iframe src="/embedded-contact"></iframe>
        """
        sitemap = """<urlset>
          <url><loc>https://acmecafe.test/leadership</loc></url>
          <url><loc>https://acmecafe.test/blog/2025/new-roast</loc></url>
        </urlset>"""
        with mock.patch.object(scrape, "_fetch_html", return_value=sitemap):
            html_urls, pdf_urls = enrich.discover_site_pages(home, "https://acmecafe.test", max_pages=10)
        # Tier 0 (contact & iframe) before Tier 1 (about) and Tier 2 (team/leadership from sitemap)
        self.assertIn("https://acmecafe.test/contact-us", html_urls[:2])
        self.assertIn("https://acmecafe.test/embedded-contact", html_urls[:2])
        self.assertIn("https://acmecafe.test/about-us", html_urls)
        self.assertIn("https://acmecafe.test/leadership", html_urls)
        self.assertNotIn("https://acmecafe.test/gallery/photo.jpg", html_urls)
        self.assertEqual(pdf_urls, ["https://acmecafe.test/docs/Company-Brochure-2025.pdf"])

    def test_branch_subpage_and_shared_host_stay_in_scope(self):
        html = (
            '<a href="/contact">Root Contact</a>'
            '<a href="/locations/other-branch/contact">Sibling</a>'
            '<a href="/locations/westside/contact">Branch Contact</a>'
        )
        urls, _ = enrich.discover_site_pages(
            html, "https://www.brightbitechain.test/locations/westside",
            max_pages=10, fetch_sitemap=True,
        )
        self.assertEqual(urls, ["https://www.brightbitechain.test/locations/westside/contact"])

        gs_html = '<a href="/contact">Google Root</a><a href="/view/mycafe/contact">Site Contact</a>'
        gs_urls, _ = enrich.discover_site_pages(
            gs_html, "https://sites.google.com/view/mycafe", max_pages=10, fetch_sitemap=True,
        )
        self.assertEqual(gs_urls, ["https://sites.google.com/view/mycafe/contact"])


class EndToEndEnrich(unittest.TestCase):
    def test_deep_enrich_pulls_second_hop_pdf_and_scores_confidence(self):
        compressed = zlib.compress(b"BT (Contact Email: bookings@alpinehotel.test) Tj ET")
        pdf = b"%PDF-1.4\nstream\n" + compressed + b"\nendstream\n%%EOF"
        pages = {
            "https://alpinehotel.test": (
                "<p>" + "Alpine Boutique Hotel welcomes guests to mountain views and hospitality. " * 6 + "</p>"
                '<a href="/about-us">About Us</a>'
                '<a href="https://wa.me/15125551234">WA</a>'
            ),
            "https://alpinehotel.test/about-us": (
                '<p>Download our hotel brochure</p>'
                '<a href="/files/Hotel-Brochure.pdf">Brochure PDF</a>'
                '<a href="https://www.instagram.com/alpinehotel_official">IG</a>'
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "raw.csv")
            out = os.path.join(tmp, "enriched.csv")
            with open(inp, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=["title", "phone", "emails", "website", "category", "address"])
                w.writeheader()
                w.writerow({
                    "title": "Alpine Hotel",
                    "phone": "",
                    "emails": "",
                    "website": "https://alpinehotel.test",
                    "category": "Hotel",
                    "address": "",
                })
            with mock.patch.object(scrape, "_fetch_cached", lambda u: pages.get(u, "")), \
                 mock.patch.object(scrape, "_fetch_html", lambda u, timeout=8: pages.get(u, "")), \
                 mock.patch.object(enrich, "_fetch_bytes", return_value=pdf), \
                 redirect_stdout(io.StringIO()):
                enrich.main(["--in", inp, "--out", out, "--no-sitemap", "--workers", "1"])
            with open(out, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["emails"], "bookings@alpinehotel.test")
        self.assertEqual(rows[0]["email_confidence"], "high")
        self.assertEqual(rows[0]["whatsapp"], "+15125551234")
        self.assertEqual(rows[0]["instagram"], "https://www.instagram.com/alpinehotel_official")

    def test_scrape_maps_only_skips_website_crawling(self):
        sent = []
        def fake_run_job(body):
            sent.append(body)
            return "job-maps-only", [{"place_id": "P1", "title": "Greenwood Cafe", "website": "https://greenwoodcafe.test", "phone": "+15125551234", "emails": ""}]
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "raw.csv")
            argv = ["scrape.py", "coffee shops in Austin TX", "30.26", "-97.74", "--maps-only", "--out", out]
            with mock.patch.object(scrape, "req", return_value=(200, b"null")), \
                 mock.patch.object(scrape, "run_job", fake_run_job), \
                 mock.patch.object(scrape, "enrich_emails") as em_crawl, \
                 mock.patch.object(scrape, "enrich_sites") as site_crawl, \
                 mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
                scrape.main()
        em_crawl.assert_not_called()
        site_crawl.assert_not_called()
        self.assertIs(sent[0]["email"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
