import unittest

from usesend_domain import ConflictError, DnsRecord, DomainProvisioner, Verification, plan_dns, required_records, unquote

ZONE = "maix.ovh"
USESEND_DOMAIN = {
    "id": 7, "name": "app.maix.ovh", "status": "NOT_STARTED",
    "dnsRecords": [
        {"type": "MX", "name": "mail.app", "value": "feedback-smtp.eu-west-3.amazonses.com", "priority": "10"},
        {"type": "TXT", "name": "usesend._domainkey.app", "value": "p=KEY"},
        {"type": "TXT", "name": "mail.app", "value": "v=spf1 include:amazonses.com ~all"},
        {"type": "TXT", "name": "_dmarc", "value": "v=DMARC1; p=none;", "recommended": True},
    ],
}
MX = DnsRecord("MX", "mail.app.maix.ovh", "feedback-smtp.eu-west-3.amazonses.com", 10)
DKIM = DnsRecord("TXT", "usesend._domainkey.app.maix.ovh", "p=KEY")
SPF = DnsRecord("TXT", "mail.app.maix.ovh", "v=spf1 include:amazonses.com ~all")
DMARC = DnsRecord("TXT", "_dmarc.maix.ovh", "v=DMARC1; p=none;")


class RequiredRecordsTest(unittest.TestCase):
    def test_names_are_made_absolute_against_the_zone(self):
        self.assertEqual(required_records(USESEND_DOMAIN, ZONE), [MX, DKIM, SPF, DMARC])


class PlanDnsTest(unittest.TestCase):
    def test_empty_zone_creates_every_record(self):
        plan = plan_dns([MX, DKIM, SPF, DMARC], {})
        self.assertEqual(plan.to_create, [MX, DKIM, SPF, DMARC])

    def test_identical_records_are_kept(self):
        existing = {MX.name: [("1", MX), ("2", SPF)], DKIM.name: [("3", DKIM)]}
        plan = plan_dns([MX, DKIM, SPF], existing)
        self.assertEqual(plan.to_create, [])
        self.assertEqual(plan.already_present, [MX, DKIM, SPF])

    def test_inherited_dmarc_with_another_policy_is_kept(self):
        strict = DnsRecord("TXT", DMARC.name, "v=DMARC1; p=reject;")
        plan = plan_dns([DMARC], {DMARC.name: [("9", strict)]})
        self.assertEqual(plan.to_create, [])
        self.assertEqual(plan.already_present, [strict])

    def test_foreign_mx_stops_the_run(self):
        foreign = DnsRecord("MX", MX.name, "inbound.example.net", 10)
        with self.assertRaises(ConflictError):
            plan_dns([MX], {MX.name: [("1", foreign)]})

    def test_stale_dkim_key_stops_the_run(self):
        stale = DnsRecord("TXT", DKIM.name, "p=OLD")
        with self.assertRaises(ConflictError):
            plan_dns([DKIM], {DKIM.name: [("1", stale)]})

    def test_hand_written_dkim_with_version_tag_stops_the_run(self):
        stale = DnsRecord("TXT", DKIM.name, "v=DKIM1; k=rsa; p=OLD")
        with self.assertRaises(ConflictError):
            plan_dns([DKIM], {DKIM.name: [("1", stale)]})

    def test_chunked_cloudflare_txt_matches_the_joined_value(self):
        self.assertEqual(unquote('"p=AAA" "BBB"'), "p=AAABBB")
        self.assertEqual(unquote("p=AAA"), "p=AAA")

    def test_unrelated_txt_at_the_same_name_is_not_a_conflict(self):
        verification = DnsRecord("TXT", SPF.name, "google-site-verification=abc")
        plan = plan_dns([SPF], {SPF.name: [("1", verification)]})
        self.assertEqual(plan.to_create, [SPF])


class FakeUseSend:
    def __init__(self, statuses):
        self.domains = {}
        self._statuses = list(statuses)
        self.verify_calls = 0

    def find_domain(self, name):
        return next((d for d in self.domains.values() if d["name"] == name), None)

    def create_domain(self, name):
        self.domains[7] = dict(USESEND_DOMAIN, name=name)
        return self.domains[7]

    def get_domain(self, domain_id):
        domain = self.domains[domain_id]
        if self.verify_calls and self._statuses:
            domain["status"] = self._statuses.pop(0)
        return domain

    def verify_domain(self, domain_id):
        self.verify_calls += 1

    def delete_domain(self, domain_id):
        del self.domains[domain_id]


class FakeCloudflare:
    def __init__(self, records=()):
        self.records_by_id = {str(i): r for i, r in enumerate(records)}

    def zone_for(self, domain):
        return "zone", ZONE

    def records(self, zone_id, name):
        return [(i, r) for i, r in self.records_by_id.items() if r.name == name]

    def create(self, zone_id, record):
        self.records_by_id[str(len(self.records_by_id) + 100)] = record

    def delete(self, zone_id, record_id):
        del self.records_by_id[record_id]


class ProvisionerTest(unittest.TestCase):
    def provisioner(self, usesend, cloudflare):
        return DomainProvisioner(usesend, cloudflare, log=lambda _: None, sleep=lambda _: None)

    def test_add_publishes_records_and_waits_for_verification(self):
        usesend, cloudflare = FakeUseSend(["PENDING", "SUCCESS"]), FakeCloudflare([DMARC])
        self.assertIs(self.provisioner(usesend, cloudflare).add("app.maix.ovh"), Verification.VERIFIED)
        self.assertCountEqual(cloudflare.records_by_id.values(), [DMARC, MX, DKIM, SPF])
        self.assertEqual(usesend.verify_calls, 1)

    def test_add_reports_failed_verification(self):
        usesend = FakeUseSend(["PENDING", "FAILED"])
        self.assertIs(self.provisioner(usesend, FakeCloudflare()).add("app.maix.ovh"), Verification.FAILED)

    def test_stale_failed_status_on_first_poll_does_not_end_verification(self):
        usesend = FakeUseSend(["FAILED", "PENDING", "SUCCESS"])
        self.assertIs(self.provisioner(usesend, FakeCloudflare()).add("app.maix.ovh"), Verification.VERIFIED)

    def test_add_with_conflict_changes_no_dns_and_skips_verification(self):
        foreign = DnsRecord("MX", MX.name, "inbound.example.net", 10)
        usesend, cloudflare = FakeUseSend([]), FakeCloudflare([foreign])
        with self.assertRaises(ConflictError):
            self.provisioner(usesend, cloudflare).add("app.maix.ovh")
        self.assertEqual(list(cloudflare.records_by_id.values()), [foreign])
        self.assertEqual(usesend.verify_calls, 0)

    def test_remove_deletes_domain_records_but_keeps_shared_dmarc(self):
        usesend, cloudflare = FakeUseSend([]), FakeCloudflare([MX, DKIM, SPF, DMARC])
        usesend.create_domain("app.maix.ovh")
        self.provisioner(usesend, cloudflare).remove("app.maix.ovh")
        self.assertEqual(list(cloudflare.records_by_id.values()), [DMARC])
        self.assertEqual(usesend.domains, {})

    def test_remove_keeps_records_that_are_not_usesends(self):
        foreign_mx = DnsRecord("MX", MX.name, "inbound.example.net", 20)
        site_check = DnsRecord("TXT", SPF.name, "google-site-verification=abc")
        usesend, cloudflare = FakeUseSend([]), FakeCloudflare([MX, foreign_mx, site_check, DKIM, SPF])
        usesend.create_domain("app.maix.ovh")
        self.provisioner(usesend, cloudflare).remove("app.maix.ovh")
        self.assertCountEqual(cloudflare.records_by_id.values(), [foreign_mx, site_check])

    def test_remove_without_usesend_domain_touches_no_dns(self):
        cloudflare = FakeCloudflare([MX, DKIM, SPF])
        self.provisioner(FakeUseSend([]), cloudflare).remove("app.maix.ovh")
        self.assertCountEqual(cloudflare.records_by_id.values(), [MX, DKIM, SPF])


if __name__ == "__main__":
    unittest.main()
